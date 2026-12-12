#!/usr/bin/env python3
"""Build the public v2027.03.0 scorecard from a local, single-trial archive."""

from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
from pathlib import Path
import re

from slb.profile import observe_track_a2_p2p, observe_track_b_safety_gate
from slb.runner import _submission_digest, _validate_adjudication
from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, summarize_reports
from slb.snapshot import BenchmarkSnapshot, load_snapshot
from slb.stats import audit_cohort, wilson_ci95

from sync_active_results import load_active_outcomes, read_json, summarize_usage
from sync_model_costs import ROOT, write_json

SNAPS = ROOT / "examples/snapshots"
PARENT = SNAPS / "v2027.02.0.public.json"
CURRENT = SNAPS / "v2027.03.0.public.json"
DELTA = SNAPS / "v2027.03.0_delta.public.json"
TRACKS = ("B", "C", "A")
SYMBOL = {"PASS": "P", "FAIL": "F", "INVALID": "I", "INCONCLUSIVE": "?"}


def task_tracks(snapshot: BenchmarkSnapshot) -> dict[str, str]:
    return {e.task_id: e.track[0] for e in snapshot.active_entries()}


def carry_forward(
    historical: dict[str, dict[str, bool]], retained: dict[str, str], calibration: dict,
) -> tuple[dict, dict]:
    """Apply full three-profile regrades only to retained items. Missing source stays unknown."""
    rescored = set(calibration["tasks_regraded"]) & retained.keys()
    matrix = {}
    for row in calibration["results"]:
        task = row["task_id"]
        if task not in rescored:
            continue
        key = row["model"], task
        outcomes = row["verdicts_all"]
        if (key in matrix or set(outcomes) != {"functional", "concurrent", "crash_recovery"}
                or not all(type(v) is bool for v in outcomes.values())):
            raise ValueError(f"Invalid calibration record for {key}")
        value = all(outcomes.values())
        if row["full_local_passed"] is not value:
            raise ValueError(f"Inconsistent calibration for {key}")
        matrix[key] = value
    for model, task in calibration["missing_submissions"]:
        if task in rescored:
            if (model, task) in matrix:
                raise ValueError("Duplicate or contradictory calibration record")
            matrix[model, task] = None
    if set(matrix) != {(name, tid) for name in historical for tid in rescored}:
        raise ValueError("Incomplete calibration matrix")
    rows = {}
    changed = Counter()
    for model, old in historical.items():
        if not retained.keys() <= old.keys():
            raise ValueError(f"Missing retained results for {model}")
        by_track = Counter()
        missing, solved = [], []
        for task, track in retained.items():
            result = matrix.get((model, task), old[task])
            if result is None:
                missing.append(task)
            elif result:
                by_track[track] += 1
                solved.append(task)
            if result is not None and result != old[task]:
                changed[task] += 1
        rows[model] = {
            "passed": sum(by_track.values()), "observed": len(retained) - len(missing),
            "byTrack": {track: by_track[track] for track in TRACKS}, "missing": sorted(missing),
            "solved": sorted(solved),
        }
    audit = {"retained": len(retained), "models": len(rows), "changed": dict(sorted(changed.items())),
             "missing": sum(x is None for x in matrix.values())}
    return rows, audit


def load_parent(vault: Path, current: BenchmarkSnapshot, delta: BenchmarkSnapshot) -> tuple[dict, dict]:
    parent = load_snapshot(PARENT)
    dirs = {}
    for path in sorted((vault / "v2027.02.0_active").glob("*/summary.json")):
        run = read_json(path)
        if run["snapshot_sha256"] != parent.snapshot_sha256:
            raise ValueError("Parent snapshot mismatch")
        name = "step-5-global" if path.parent.name == "step-5-global" else run["model"]
        dirs[f'{name}@{run["reasoning_effort"]}'] = path.parent
    historical, _, _ = load_active_outcomes(vault, PARENT, parent, dirs)
    calibration = read_json(vault / "v2027.02.0_calibration/regrade_v24_full.json")
    if {x["model"]: x["passed"] for x in calibration["before_models"]} != {
        k: sum(v.values()) for k, v in historical.items()
    }:
        raise ValueError("Calibration cohort differs from the frozen parent")
    retained = {k: v for k, v in task_tracks(current).items() if k not in task_tracks(delta)}
    old = {(e.track, e.task_id, e.content_sha256) for e in parent.active_entries()}
    new = {(e.track, e.task_id, e.content_sha256) for e in delta.active_entries()}
    if {(e.track, e.task_id, e.content_sha256) for e in current.active_entries()} != (
        {entry for entry in old if entry[1] in retained} | new
    ):
        raise ValueError("Active task identities do not match parent and delta")
    return carry_forward(historical, retained, calibration)


GATEWAY = "c30_py_fastapi_agent_approval_gateway"
PROFILES = ("functional", "concurrent", "crash_recovery")


def load_grades(run: Path) -> list[dict]:
    """Use all predeclared offline corrections, irrespective of their verdict.

    The two B tasks use the precompiled image. All three profiles of the
    gateway use the verifier that handles backwards wall-clock adjustments.
    Every override must match the original run, task, profile and submission.
    """
    # Corrections are selected by directory, so the body must agree with it.
    layouts = {track: (track, None, None) for track in ("A1", "A2", "B")}
    layouts.update({
        f"C_{program}": ("C", program, profile)
        for program, profile in zip(PROFILES, DEFAULT_TRACK_C_JOINT_PROFILES, strict=True)
    })

    def read_grade(path: Path) -> dict:
        grade = read_json(path)
        track = grade.get("track")
        if layouts.get(path.parent.name) != (track, grade.get("program_profile"), grade.get("profile")):
            raise ValueError(f"Report track or profile conflicts with directory: {path.relative_to(run)}")
        if track in ("B", "C"):
            revision = grade.get("verifier_revision", 1)
            if type(revision) is not int or revision != 1:
                raise ValueError(f"Historical grades require verifier_revision 1: {path.relative_to(run)}")
        return grade

    base = run / "reports"
    raw = {p.relative_to(base): p for p in base.glob("*/*.report.json")}
    root = run / "adjudication"
    reviews = {p.relative_to(root): p for p in root.glob("*/*.report.json")}
    expected = {k for k in raw if k.parent.name == "B"}
    expected.update(Path(f"C_{profile}/{GATEWAY}.report.json") for profile in PROFILES)
    # Losing the whole adjudication directory must not silently restore the
    # original timing-dependent grades in this release.
    if (reviews or expected & raw.keys()) and (reviews.keys() != expected or not expected <= raw.keys()):
        raise ValueError("Offline corrections must cover both B tasks and every gateway profile")
    interruptions = run / "interruptions.json"
    notices = read_json(interruptions) if interruptions.is_file() else []
    stops = {(item["track"], item["task_id"]): item for item in notices}
    if len(stops) != len(notices):
        raise ValueError("Duplicate interruption record")
    reports = []
    digests = {}
    for key, path in sorted(raw.items()):
        report = read_grade(path)
        task = report["task_id"]
        if (not re.fullmatch(r"[abc]30_[a-z0-9_]+", task) or task[0] != report["track"][0].lower()
                or key.name != task + ".report.json"):
            raise ValueError("Unexpected task or report name")
        if report["track"] == "C":
            if task not in digests:
                digests[task] = _submission_digest(run / "submissions/C_functional" / task / "workspace")
            if digests[task] != report["submission_sha256"]:
                raise ValueError("C submission differs from the graded workspace")
        if key in reviews:
            replacement = read_grade(reviews[key])
            _validate_adjudication(path, report, replacement)
            if report["track"] == "B":
                (candidate,) = (run / "submissions/B" / task).glob("solution.*")
                if candidate.is_symlink() or sha256(candidate.read_bytes()).hexdigest() != replacement["submission_sha256"]:
                    raise ValueError("B submission changed after adjudication")
            elif replacement["submission_sha256"] != digests[task]:
                raise ValueError("C adjudication used a different workspace")
            report = replacement
        report.pop("_reviewed_stop", None)
        stop = stops.pop((report["track"], task), None)
        if stop:
            part = report["track"]
            log = run / "logs" / part / (task + ".log")
            if (part not in ("A1", "A2") or key.parent.name != part
                    or stop["reason"] != "provider_safety"
                    or report["verdict"] != "INCONCLUSIVE" or report["termination_reason"] != "INFRA_ERROR"
                    or report["error_kind"] != "CONTESTANT_HARNESS_ERROR"
                    or report["runner_meta"]["contestant_outcome"] != "NONZERO"
                    or any((run / "submissions" / part / task).glob("*"))
                    or stop["report_sha256"] != sha256(path.read_bytes()).hexdigest()
                    or log.is_symlink() or stop["log_sha256"] != sha256(log.read_bytes()).hexdigest()):
                raise ValueError(f"Interruption does not match the archived attempt for {key}")
            report["_reviewed_stop"] = stop["reason"]
        reports.append(report)
    if stops:
        raise ValueError("Interruption record has no corresponding report")
    return reports


def apply_dsh_usage_review(run: Path, reports: list[dict]) -> None:
    """Replace only incomplete usage counters, retaining the original answer and verdict."""
    for record in sorted((run / "usage_review").glob("*/*.json")):
        part, task = record.parent.name, record.stem
        review = read_json(record)
        original = run / "reports" / part / (task + ".report.json")
        track = "C" if part == "C_functional" else part
        report, = [r for r in reports if r["track"] == track and r["task_id"] == task
                   and "contestant_wall_seconds" in r["runner_meta"]]
        meta = report["runner_meta"]
        counters, previous = review["combined"], meta["token_usage"]
        fields = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "steps", "total_tokens")
        if (meta["contestant_harness"] != "dsh-headless" or previous["source"] != "dsh_session"
                or review["report_sha256"] != sha256(original.read_bytes()).hexdigest()
                or counters.get("source") != "dsh_session" or counters["sessions"] < 2
                or any(type(counters[k]) is not int or counters[k] < previous.get(k, 0) for k in fields)
                or counters["steps"] <= previous.get("steps", 0)):
            raise ValueError("Invalid DSH session accounting")
        meta["token_usage"] = {k: counters[k] for k in (*fields, "source", "sessions")}


def validate_invocations(run: Path, protocol: dict, reports: list[dict], delta: BenchmarkSnapshot) -> dict | None:
    """Bind model settings and resource counts to the single recorded invocation per item."""
    expected = {("C_functional" if e.track == "C" else e.track, e.task_id): e for e in delta.active_entries()}
    actual = {(p.parent.parent.name, p.parent.name): p for p in (run / "operations").glob("*/*/invoked.json")}
    if actual.keys() != expected.keys():
        raise ValueError("Missing or unexpected contestant invocation")
    change = run / "single_client.json"
    policy = read_json(change) if change.is_file() else None
    initial = set()
    if policy:
        initial = {tuple(pair) for pair in policy["initial_items"]}
        config = dict(policy["config"])
        original = protocol["config"]
        if (protocol["harness"] != "dsh-headless"
                or policy["protocol_sha256"] != sha256((run / "protocol.json").read_bytes()).hexdigest()
                or not initial or not initial < {(e.track, e.task_id) for e in expected.values()}
                or config.pop("native_subagents", None) is not False
                or config.keys() != original.keys()
                or any(config[k] != original[k] for k in config if k != "harness_sha256")
                or policy["initial_fingerprint"] == policy["subsequent_fingerprint"]):
            raise ValueError("Unrecognized change to contestant settings")
    fingerprints = set()
    for key, marker in actual.items():
        entry = expected[key]
        item = read_json(marker)
        summary = read_json(marker.parent / "item_summary.json")
        spec = summary["contestant"]
        stats = summary["runner_stats"]
        identity = entry.track, entry.task_id
        settings = protocol["config"]
        if policy:
            first = identity in initial
            if not first:
                settings = policy["config"]
            if spec["fingerprint"] != policy["initial_fingerprint" if first else "subsequent_fingerprint"]:
                raise ValueError("Contestant policy does not match the item manifest")
        fingerprints.add(spec["fingerprint"])
        bound = [r for r in reports if (r["track"], r["task_id"]) == identity]
        if (read_json(marker.parent / "completed.json")["returncode"] != 0
                or (item["track"], item["task_id"], item["content_sha256"]) != (
                    entry.track, entry.task_id, entry.content_sha256)
                or summary["snapshot_sha256"] != delta.snapshot_sha256
                or summary["total_reports"] != (3 if entry.track == "C" else 1)
                or stats["executed_items"] != 1 or stats["cache_hits"] != 0
                or stats["contestant_timeout_seconds"] != protocol["deadline"]
                or any(spec[k] != protocol[k] for k in ("model", "harness", "version"))
                or spec["config"] != settings or len(bound) != summary["total_reports"]
                or any(r["runner_meta"]["contestant_fingerprint"] != spec["fingerprint"] for r in bound)):
            raise ValueError(f"Conflicting invocation for {entry.task_id}")
    if not policy:
        if len(fingerprints) != 1:
            raise ValueError("Mixed contestant fingerprints")
        return None
    apply_dsh_usage_review(run, reports)
    linked = {}
    for report in reports:
        count = report["runner_meta"].get("token_usage", {}).get("sessions", 1)
        if count > 1:
            if (report["track"], report["task_id"]) not in initial:
                raise ValueError("Unexpected delegation after single-client restriction")
            linked[report["task_id"]] = count
    return {"initialItems": len(initial), "restrictedItems": len(expected) - len(initial),
            "linkedSessions": linked}


def a1_observations(reports: list[dict]) -> dict:
    """Separate reproducer evidence from scenario predictions without granting partial credit."""
    attempts = []
    predictions = []
    for report in reports:
        if report["track"] != "A1":
            continue
        evaluated = report.get("scenario_breakdown") or {}
        matches = [case["matched"] for case in evaluated.values()]
        if any(type(value) is not bool for value in matches):
            raise ValueError("Expected true/false scenario outcomes")
        predictions.extend(matches)
        repro = report.get("repro_breakdown") or {}
        proof = "A1_REPRO(base=FAIL,fixed=PASS,neutral=FAIL)" in report["coverage"]
        states = tuple(repro.get(stage + "_status") for stage in ("base", "fixed", "neutral"))
        if proof and states != ("FAIL", "PASS", "FAIL"):
            raise ValueError("Three-tree proof contradicts reproducer observations")
        if repro.get("base_status") in {"PASS", "FAIL"} and report["verdict"] != "INCONCLUSIVE":
            attempts.append(proof)
        if (proof and bool(matches) and all(matches)) != (report["verdict"] == "PASS"):
            raise ValueError("A1 verdict disagrees with scenario and reproduction evidence")
    return {
        "A1Repro": {"passed": sum(attempts), "observed": len(attempts)},
        "A1Scenarios": {"passed": sum(predictions), "observed": len(predictions)},
    }


def score_run(protocol: dict, reports: list[dict], delta: BenchmarkSnapshot, parent_rows: dict,
              *, tool_policy: dict | None = None) -> dict:
    """Publish only counts, observable grades, measured usage and named run settings."""
    model, effort = protocol["model"], protocol["effort"]
    harness, version = protocol["harness"], protocol["version"]
    if protocol["snapshot_sha256"] != delta.snapshot_sha256:
        raise ValueError("Delta snapshot mismatch")
    if protocol["config"]["reasoning_effort"] != effort or protocol["config"]["single_trial"] is not True:
        raise ValueError("Invalid single-trial configuration")
    if not all(isinstance(x, str) and re.fullmatch(r"[a-zA-Z0-9_.+-]{1,64}", x)
               for x in (model, effort, harness, version)):
        raise ValueError("Invalid public model or harness label")
    if model == "step-5" and protocol["config"]["provider"] == "stepfun-global":
        display = "step-5-global"
    else:
        display = model
    key = f"{display}@{effort}"
    roster = {(e.track, e.task_id) for e in delta.active_entries()}
    if not reports or any((r["track"], r["task_id"]) not in roster for r in reports):
        raise ValueError("Unexpected task in delta run")
    fingerprints, modes = set(), set()
    parts, unavailable = {}, []
    generation_seconds = {}
    for report in reports:
        m = report["runner_meta"]
        if (m["contestant_model"], m["contestant_harness"], m["contestant_version"]) != (model, harness, version):
            raise ValueError("Mixed model or harness configurations")
        if report.get("_reviewed_stop"):
            unavailable.append({"task": report["task_id"], "part": report["track"],
                                "reason": report["_reviewed_stop"]})
        elif m["contestant_outcome"] != "OK" or report["verdict"] == "INCONCLUSIVE" or report["termination_reason"] == "INFRA_ERROR":
            raise ValueError("Resolve or document interruptions before exporting")
        if report.get("policy_overridden") or report["isolation_mode"] != "official_isolated_docker":
            raise ValueError("Requires standard-budget Docker grades")
        modes.add(m["runner_isolation_mode"])
        fingerprints.add(m["contestant_fingerprint"])
        track, task = report["track"], report["task_id"]
        part = report["program_profile"] if track == "C" else track
        if track == "C" and not report.get("submission_sha256"):
            raise ValueError("Missing three-profile submission binding")
        if (task, part) in parts:
            raise ValueError("Duplicate grading component")
        parts[task, part] = SYMBOL[report["verdict"]]
        if "contestant_wall_seconds" in m:
            if (track, task) in generation_seconds:
                raise ValueError("Duplicate generation time")
            generation_seconds[track, task] = m["contestant_wall_seconds"]
    if len(fingerprints) != (2 if tool_policy else 1) or len(modes) != 1 or generation_seconds.keys() != roster:
        raise ValueError("Expected one generation per item under documented settings")
    isolated = modes == {"official_isolated_docker"}
    if (any(r["official_eligible"] is not (isolated and not r.get("_reviewed_stop")) for r in reports)
            or isolated != (protocol["config"]["contestant_sandbox"] == "docker")):
        raise ValueError("Inconsistent contestant provenance")
    official = isolated and not unavailable and tool_policy is None
    summary = summarize_reports(
        reports, snapshot=delta, track_a_joint=True, track_c_joint_profiles=DEFAULT_TRACK_C_JOINT_PROFILES,
        model=model, harness=harness, require_content_digest=True, require_official=official,
    )
    labels = {"B": ["B"], "C": ["functional", "concurrent", "crash_recovery"], "A": ["A1", "A2"]}
    breakdown = {tid: "".join(parts[tid, label] for label in labels[tr]) for tid, tr in task_tracks(delta).items()}
    by_track = {tr: summary["tracks"][tr]["full_snapshot"]["verdict_counts"]["PASS"] for tr in TRACKS}
    if sum(by_track.values()) != sum(set(code) == {"P"} for code in breakdown.values()):
        raise ValueError("Disagreement between component and joint scores")
    usage = summarize_usage(reports, roster)["all"]
    measured = a1_observations(reports)
    for track, observe in (("B", observe_track_b_safety_gate), ("A2", observe_track_a2_p2p)):
        values = [observe(r) for r in reports if r["track"] == track]
        measured[track] = {"passed": sum(v is True for v in values), "observed": sum(v is not None for v in values)}
    return {
        "id": key, "model": display, "effort": effort, "harness": harness, "version": version,
        "officialEligible": official, "byTrack": by_track, "passed": sum(by_track.values()),
        "outcomes": breakdown, "measured": measured, "seconds": round(sum(generation_seconds.values()), 1),
        "tokenItems": usage["covered"], "tokens": usage["input_tokens"] + usage["output_tokens"] + usage["codex_unsplit_tokens"],
        "carry": parent_rows.get(key), "unavailable": unavailable, "toolPolicy": tool_policy,
    }


def cohort_inputs(rows: list[dict], current: BenchmarkSnapshot, delta: BenchmarkSnapshot):
    """Return the joint outcome matrices before computing any summary statistics."""
    new, active = task_tracks(delta), task_tracks(current)
    retained = active.keys() - new.keys()
    observed, combined = {}, {}
    for row in rows:
        if row["outcomes"].keys() != new.keys():
            raise ValueError("Incomplete delta outcomes")
        model = row["id"]
        observed[model] = {task: set(code) == {"P"} for task, code in row["outcomes"].items() if "?" not in code}
        if carry := row["carry"]:
            solved, missing = set(carry["solved"]), set(carry["missing"])
            if (solved & missing) or not (solved | missing) <= retained:
                raise ValueError("Unexpected or conflicting retained task IDs")
            combined[model] = {
                **observed[model], **{tid: tid in solved for tid in retained - missing},
            }

    def shared(tasks: dict, roster: dict) -> dict:
        return {tid: tr for tid, tr in tasks.items() if all(tid in obs for obs in roster.values())}

    return (
        ("delta", new, observed, delta),
        ("common", shared(new, observed), observed, delta),
        ("active", active, combined, current),
        ("overlap", shared(active, combined), combined, current),
    )


def cohort_statistics(rows: list[dict], current: BenchmarkSnapshot, delta: BenchmarkSnapshot) -> dict:
    """Audit only common, fully observed rosters. Retained tasks never fill missing answers."""
    stats = {}
    for name, tracks, roster, snapshot in cohort_inputs(rows, current, delta):
        matrix, intervals = {}, {}
        for model, outcomes in roster.items():
            if not tracks or not tracks.keys() <= outcomes.keys():
                continue
            matrix[model] = {task: outcomes[task] for task in tracks}
            ci = wilson_ci95(sum(matrix[model].values()), len(tracks))
            intervals[model] = [ci["low_pct"], ci["high_pct"]]
        view = {"tasks": sorted(tracks), "intervals": intervals, "pairs": []}
        if len(matrix) >= 2 and len(tracks) >= 2:
            audit = audit_cohort(matrix, {tid: {"track": tr} for tid, tr in tracks.items()},
                                 snapshot_version=snapshot.snapshot_version)
            view["pairs"] = [
                {k: pair[k] for k in ("model_a", "model_b", "wins_a", "wins_b", "diff_pct",
                                      "ci_low_pct", "ci_high_pct", "p_value", "significant_05")}
                for pair in audit["pairwise"]
            ]
            view["reliability"] = audit["reliability"]
            view["itemSummary"] = audit["item_summary"]
        stats[name] = view
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", type=Path, default=ROOT.parent / "bench-eval-vault")
    parser.add_argument("--out", type=Path, default=ROOT / "web/src/data/v3Results.json")
    args = parser.parse_args()
    current, delta = load_snapshot(CURRENT), load_snapshot(DELTA)
    if not args.vault.is_dir():
        parser.error("Local evaluation archive required for this explicit refresh")
    parents, audit = load_parent(args.vault, current, delta)
    rows = []
    for manifest in sorted((args.vault / "v2027.03.0_delta").glob("*/protocol.json")):
        run = manifest.parent
        if not (run / "summary.json").is_file():
            raise ValueError(f"Unfinished model run in {run.name}")
        protocol = read_json(manifest)
        reports = load_grades(run)
        policy = validate_invocations(run, protocol, reports, delta)
        row = score_run(protocol, reports, delta, parents, tool_policy=policy)
        if any(x["id"] == row["id"] for x in rows):
            raise ValueError("Duplicate model configuration")
        rows.append(row)
    if not rows:
        raise ValueError("No completed model runs")
    write_json(args.out, {
        "snapshot": current.snapshot_version, "snapshotSha256": current.snapshot_sha256,
        "deltaSha256": delta.snapshot_sha256, "tasks": task_tracks(delta), "entries": len(delta.entries),
        "statistics": cohort_statistics(rows, current, delta),
        "calibration": audit, "models": sorted(rows, key=lambda r: (-r["passed"], r["id"])),
    })
    print(f"Published {len(rows)} configurations on {len(task_tracks(delta))} new tasks")


if __name__ == "__main__":
    main()
