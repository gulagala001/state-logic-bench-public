#!/usr/bin/env python3
"""Explain which tasks separate a single-trial cohort, without ranking or selecting tasks.

Input: {"tasks":{"task_id":"B", ...},"models":[{"id":"config","outcomes":{"task_id":"P", ...}}, ...]}.
A=A1/A2, B=one grade, C=functional/concurrent/crash_recovery. See --help.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
import re

from slb.core import IRValidationError, parse_json_str
from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, load_reports_from_paths, summarize_reports
from slb.snapshot import load_snapshot
from slb.stats import exact_mcnemar, paired_bootstrap_diff_ci, pearson_corr, wilson_ci95

DEFAULT = Path(__file__).resolve().parents[1] / "web/src/data/v3Results.json"
PARTS = {"A": ("A1", "A2"), "B": ("B",), "C": ("functional", "concurrent", "crash_recovery")}


def _label(value) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and value.isprintable()


def _count(actual, expected, label):
    if type(actual) is not int or actual != expected:
        raise ValueError(f"{label}: expected {expected}, got {actual!r}")


def _cohort(data):
    tasks = data.get("tasks")
    if not isinstance(tasks, dict) or not tasks:
        raise ValueError("Nonempty tasks map required")
    for task, track in tasks.items():
        if not _label(task) or not isinstance(track, str) or track not in PARTS:
            raise ValueError(f"Invalid task ID or track: {task!r}: {track!r}")
    if "entries" in data:
        # A uses two invocations; C uses one invocation, three grades.
        _count(data["entries"], len(tasks) + list(tasks.values()).count("A"), "entries")
    rows = data.get("models")
    if not isinstance(rows, list) or len(rows) < 2:
        raise ValueError("At least two model configurations required")
    outcomes = {}
    for row in rows:
        model = row.get("id") if isinstance(row, dict) else None
        if not _label(model) or model in outcomes:
            raise ValueError(f"Invalid or duplicate configuration ID: {model!r}")
        codes = row.get("outcomes")
        if not isinstance(codes, dict) or codes.keys() != tasks.keys():
            raise ValueError(f"{model}: outcomes must cover exactly the task roster; encode missing parts as ?")
        passes = Counter()
        for task, code in codes.items():
            track = tasks[task]
            if (not isinstance(code, str) or len(code) != len(PARTS[track])
                    or set(code) - set("PFI?")):
                raise ValueError(f"{model}/{task}: invalid {track} outcome {code!r}")
            if set(code) == {"P"}:
                passes[track] += 1
        if "passed" in row:
            _count(row["passed"], sum(passes.values()), f"{model} passed")
        if "byTrack" in row:
            counts = row["byTrack"]
            if not isinstance(counts, dict) or not set(tasks.values()) <= counts.keys() <= PARTS.keys():
                raise ValueError(f"{model}: invalid byTrack coverage")
            for track, count in counts.items():
                _count(count, passes[track], f"{model} byTrack.{track}")
        if "unavailable" in row:
            notes = row["unavailable"]
            if not isinstance(notes, list):
                raise ValueError(f"{model}: unavailable must be a list")
            gaps = {(t, part) for t, code in codes.items()
                    for part, symbol in zip(PARTS[tasks[t]], code) if symbol == "?"}
            for note in notes:
                if not isinstance(note, dict) or not all(_label(note.get(k)) for k in ("task", "part", "reason")):
                    raise ValueError(f"{model}: invalid unavailable record")
                task, part = note["task"], note["part"]
                # Some clients annotate an entire unavailable submission, not its three grades.
                if part == "C" and codes.get(task) == "???":
                    parts = PARTS["C"]
                else:
                    parts = (part,)
                for component in parts:
                    if (task, component) not in gaps:
                        raise ValueError(f"{model}: duplicate or inconsistent unavailable record")
                    gaps.remove((task, component))
            if gaps:
                raise ValueError(f"{model}: missing unavailable records")
        outcomes[model] = codes
    return dict(sorted(tasks.items())), dict(sorted(outcomes.items()))


def _components(tasks, outcomes):
    # Do not claim a runtime failure from an invalid submission. Preserve I in
    # the code histogram and count it as a non-pass, distinct from missing (?).
    a, c = (Counter(row[t] for row in outcomes.values() for t in tasks
                    if tasks[t] == track and "?" not in row[t]) for track in ("A", "C"))
    return {
        "A": {
            "observed": a.total(), "codes": dict(sorted(a.items())),
            "both": a["PP"], "only_a1": a["PF"] + a["PI"], "only_a2": a["FP"] + a["IP"],
            "neither": sum(n for code, n in a.items() if "P" not in code),
        },
        "C": {
            "observed": c.total(), "codes": dict(sorted(c.items())),
            "functional_pass": sum(n for code, n in c.items() if code[0] == "P"),
            "joint_pass": c["PPP"],
            "lost_after_functional": [
                {"model": model, "task": t, "code": code,
                 "nonpassing_profiles": [p for p, symbol in zip(PARTS["C"], code) if symbol != "P"]}
                for model, row in outcomes.items() for t in tasks
                if tasks[t] == "C" and (code := row[t])[0] == "P" and "?" not in code and code != "PPP"
            ],
        },
    }


def _groups(patterns):
    groups = defaultdict(list)
    for key, vector in patterns.items():
        groups[tuple(vector)].append(key)
    return [group for group in groups.values() if len(group) > 1]


def audit(data: dict) -> dict:
    tasks, rows = _cohort(data)
    missing = {t: {m: row[t] for m, row in rows.items() if "?" in row[t]} for t in tasks}
    common = [t for t in tasks if not missing[t]]
    if not common:
        raise ValueError("No jointly observed tasks across the cohort")
    vectors = {m: [int(set(row[t]) == {"P"}) for t in common] for m, row in rows.items()}
    totals = [sum(v) for v in vectors.values()]
    columns = dict(zip(common, zip(*vectors.values()), strict=True))
    groups = {"all_pass": [], "all_nonpass": [], "different": []}
    tracks = {tr: {"common": 0, "passed": 0, "observed": 0,
                   "all_pass": 0, "all_nonpass": 0, "different": 0,
                   "discordant_pair_tasks": 0, "pair_tasks": 0} for tr in PARTS}
    items = {}
    for t, col in columns.items():
        k = sum(col)
        kind = "all_pass" if k == len(rows) else "all_nonpass" if not k else "different"
        groups[kind].append(t)
        # Every pass/non-pass split creates k*(m-k) pairwise disagreements.
        discordant = k * (len(rows) - k)
        tr = tracks[tasks[t]]
        tr["common"] += 1
        tr["passed"] += k
        tr["observed"] += len(rows)
        tr[kind] += 1
        tr["discordant_pair_tasks"] += discordant
        tr["pair_tasks"] += len(rows) * (len(rows) - 1) // 2
        rest = [score - bit for score, bit in zip(totals, col)]
        items[t] = {"track": tasks[t], "passed": k, "discordant_pair_tasks": discordant,
                    "r_ir": pearson_corr(col, rest) if len(rows) >= 3 else None}

    pairs = []
    for a, b in combinations(rows, 2):
        va, vb = vectors[a], vectors[b]
        pairs.append({
            "model_a": a, "model_b": b,
            "only_a": [t for t, x, y in zip(common, va, vb) if x > y],
            "only_b": [t for t, x, y in zip(common, va, vb) if y > x],
            **exact_mcnemar(va, vb), **paired_bootstrap_diff_ci(va, vb),
        })
    return {
        "scope": "common_tasks_only", "configurations": list(rows), "roster_size": len(tasks),
        "common": common, "excluded": {t: gap for t, gap in missing.items() if gap},
        **groups, "by_track": tracks, "items": items,
        "identical_joint_models": _groups(vectors), "identical_joint_tasks": _groups(columns),
        "common_wilson_ci95": {m: wilson_ci95(sum(v), len(v)) for m, v in vectors.items()},
        "pairs": pairs,
        "common_components": _components({t: tasks[t] for t in common}, rows),
        "all_observed_components": _components(tasks, rows),
        "limits": [
            "Diagnostic only. Neither a ranking nor a rule for selecting or retiring tasks.",
            "P=pass, F=fail, I=invalid submission (non-pass), ?=missing (excluded, never a loss).",
            "All comparisons use one common intersection. All-observed component counts are descriptive only.",
            "Item-rest correlations are omitted below three configurations. Small or related cohorts are unstable.",
            "By track, observed counts configuration-task results. Pair-tasks count unordered pairs per shared task, not independent trials.",
            "Identical joint vectors do not imply equivalent systems. Pairwise p-values are unadjusted.",
            "Intervals describe task sampling, not repeated runs. Aggregate codes cannot verify submission identity.",
        ],
    }


def _contrast(tasks, observed):
    """One family of exact, task-paired tests; no imputation of component codes."""
    vectors = {name: [int(row[t]) for t in tasks] for name, row in sorted(observed.items())}
    mixed = [t for t, col in zip(tasks, zip(*vectors.values()), strict=True) if len(set(col)) > 1]
    pairs = []
    for a, b in combinations(vectors, 2):
        test = exact_mcnemar(vectors[a], vectors[b])
        pairs.append({"model_a": a, "model_b": b, "wins_a": test["wins_a"], "wins_b": test["wins_b"],
                      "p_exact": test["p_value_exact"]})
    adjusted = 0.0
    for i, pair in enumerate(sorted(pairs, key=lambda r: r["p_exact"])):
        adjusted = min(1.0, max(adjusted, (len(pairs) - i) * pair["p_exact"]))
        pair["p_holm"] = adjusted
    return {"tasks": sorted(tasks), "different": sorted(mixed), "pairs": pairs,
            "passed": {k: sum(v) for k, v in vectors.items()}}


def release_contrasts():
    """Recalculate only from the bundled public snapshot and observed scorecard."""
    from sync_v3_results import CURRENT, DELTA, cohort_inputs, task_tracks

    data = parse_json_str(DEFAULT.read_text(encoding="utf-8"))
    current, delta = load_snapshot(CURRENT), load_snapshot(DELTA)
    tasks, _ = _cohort(data)
    if (data["snapshotSha256"] != current.snapshot_sha256 or data["deltaSha256"] != delta.snapshot_sha256
            or tasks != task_tracks(delta)):
        raise ValueError("Published scorecard differs from the release manifest")
    result = {}
    for name, tracks, rows, _ in cohort_inputs(data["models"], current, delta):
        if name not in ("common", "overlap"):
            continue
        result[name] = _contrast(tracks, rows)
        result[name]["without_track"] = {
            tr: _contrast({t: v for t, v in tracks.items() if v != tr}, rows) for tr in PARTS
        }
    result["limits"] = [
        "Holm adjusts all pairs within each displayed roster, not across sensitivity analyses.",
        "Track omissions are exploratory. Overlap includes historical scores and mixed environments.",
        "These are configuration gaps in a single trial; they do not demonstrate repeatability.",
    ]
    return result


def replication(data: dict) -> dict:
    """Compare configurations across matched rounds. Each task has one vote."""
    rounds = data.get("rounds")
    if not isinstance(rounds, list) or len(rounds) < 2 or "models" in data or "tasks" not in data:
        raise ValueError("Expected at least two rounds with one shared task roster")
    observations = []
    for models in rounds:
        tasks, rows = _cohort({"tasks": data["tasks"], "models": models})
        if observations and rows.keys() != observations[0].keys():
            raise ValueError("All rounds need the same configuration labels")
        observations.append(rows)
    common = [t for t in tasks if all("?" not in v[t] for row in observations for v in row.values())]
    if not common:
        raise ValueError("No complete task across all rounds")
    scores, flips, totals = {}, {}, {}
    for name in rows:
        scores[name] = {t: [int(set(r[name][t]) == {"P"}) for r in observations] for t in common}
        flips[name] = [t for t, v in scores[name].items() if len(set(v)) > 1]
        totals[name] = [sum(values) for values in zip(*scores[name].values(), strict=True)]
    pairs = []
    for a, b in combinations(rows, 2):
        diffs = {t: [x - y for x, y in zip(scores[a][t], scores[b][t], strict=True)] for t in common}
        # A sign test over whole tasks, not over repeated grades or attempts.
        signs = exact_mcnemar([int(sum(v) > 0) for v in diffs.values()],
                              [int(sum(v) < 0) for v in diffs.values()])
        pairs.append({
            "model_a": a, "model_b": b,
            "always_only_a": [t for t, v in diffs.items() if min(v) > 0],
            "always_only_b": [t for t, v in diffs.items() if max(v) < 0],
            "reversals": [t for t, v in diffs.items() if min(v) < 0 < max(v)],
            "more_passes_a": signs["wins_a"], "more_passes_b": signs["wins_b"],
            "ties": len(common) - signs["discordant"], "sign_test_p": signs["p_value_exact"],
        })
    return {
        "round_count": len(rounds), "common": common, "excluded": sorted(set(tasks) - set(common)),
        "by_round": totals, "changed_tasks": flips, "pairs": pairs,
        "limits": [
            "One paired comparison per task. Any missing part excludes that task from all rounds.",
            "Exact two-sided sign tests omit ties and assume independent tasks. P-values are unadjusted.",
            "Repeated observations do not establish equivalence, generalization or independence.",
        ],
    }


def _read_run(root: Path, *, allow_shards: bool):
    # A run is either a direct suite or a directory of independent per-task
    # runs. Read original reports, never follow cache_source from report text.
    roots = [root]
    if allow_shards and not (root / "summary.json").exists():
        roots = sorted(root.iterdir())
    reports = []
    sources = {}
    config = None
    for source in roots:
        if source.is_symlink() or (source / "adjudication").exists() or any(
                (source / p).is_symlink() for p in ("summary.json", "reports")):
            raise ValueError("Requires direct runner outputs, not corrections or links")
        summary = parse_json_str((source / "summary.json").read_text(encoding="utf-8"))
        stats = summary["runner_stats"]
        settings = (stats["runner_isolation_mode"], stats["contestant_timeout_seconds"],
                    stats["sandbox"], stats["contestant_sandbox"])
        current = (summary["snapshot_sha256"], summary["contestant"], settings)
        if config is not None and config != current:
            raise ValueError("Incompatible shards")
        config = current
        shard = load_reports_from_paths([source / "reports"])
        _count(summary["total_reports"], len(shard), "total_reports")
        if not shard:
            raise ValueError("Empty run")
        for rep in shard:
            sources[rep["task_id"], rep["track"]] = source
        reports.extend(shard)
    if config is None:
        raise ValueError("Missing runner evidence")
    return (*config, reports, sources)


def from_runs(snapshot_path: Path, runs: list[str], *, repeated: bool = False) -> dict:
    """Load complete, unadjusted runner outputs, without publishing paths or submission data."""
    snapshot = load_snapshot(snapshot_path)
    if any(entry.is_private_anchor for entry in snapshot.entries):
        raise ValueError("Only public tasks can be audited")
    roster = snapshot.expected_roster()
    tasks = {tid: track[0] for track, tid in roster}
    if set(roster) != {(part, tid) for tid, tr in tasks.items()
                       for part in (PARTS["A"] if tr == "A" else (tr,))}:
        raise ValueError("Ambiguous or unpaired task roster")
    symbols = {"PASS": "P", "FAIL": "F", "INVALID": "I", "INCONCLUSIVE": "?"}
    contracts, rows, contestants = {}, defaultdict(list), {}
    log_digests = set()
    policy = None
    for run in runs:
        name, _, path = run.partition("=")
        if not _label(name) or not path or (not repeated and name in rows):
            raise ValueError("Expected distinct NAME=RUN_ROOT labels")
        digest, contestant, settings, reports, sources = _read_run(Path(path), allow_shards=repeated)
        fp = contestant["fingerprint"]
        if (digest != snapshot.snapshot_sha256 or not re.fullmatch("[0-9a-f]{64}", fp)
                or any(key != name and item["fingerprint"] == fp for key, item in contestants.items())
                or contestants.setdefault(name, contestant) != contestant):
            raise ValueError("Snapshot mismatch, duplicate contestant or changed configuration")
        if policy is not None and settings != policy:
            raise ValueError("Mixed runner or grading policy")
        policy = settings
        summarize_reports(reports, expected_roster=roster, require_content_digest=True, track_a_joint=True,
                          track_c_joint_profiles=DEFAULT_TRACK_C_JOINT_PROFILES)
        parts, invocations = {}, {}
        for rep in reports:
            tid, track, meta = rep["task_id"], rep["track"], rep["runner_meta"]
            part = rep.get("program_profile") or rep.get("http_profile") or track
            isolation = ("in_process_formal" if track == "A1" and rep.get("a1_mode") != "exec_repro"
                         else settings[2]["isolation_mode"])
            if (part not in PARTS[tasks[tid]] or rep.get("policy_overridden")
                    or meta["sandbox_isolation_mode"] != isolation
                    or meta["runner_isolation_mode"] != policy[0]
                    or meta.get("contestant_timeout_seconds", policy[1]) != policy[1]
                    or any(meta["contestant_" + key] != contestant[key]
                           for key in ("model", "harness", "version", "fingerprint"))):
                raise ValueError("Mixed contestant settings or invalid grading component")
            parts[tid, part] = symbols[rep["verdict"]]
            if repeated and (track != "C" or part == "functional"):
                # Reject an archive replay as a second attempt, even if copied
                # to a new path. Identical answers alone do not imply reuse.
                folder = "C_functional" if track == "C" else track
                source = sources[tid, track]
                log = source / "logs" / folder / f"{tid}.log"
                if (meta.get("cached") is not False or meta.get("cache_source")
                        or log.resolve() != source.resolve() / "logs" / folder / f"{tid}.log"
                        or not log.is_file() or not log.stat().st_size):
                    raise ValueError("Missing original generation record")
                key = (tid, track, sha256(log.read_bytes()).digest())
                if key in log_digests:
                    raise ValueError("Duplicate generation record")
                log_digests.add(key)
            outcome = meta["contestant_outcome"]
            if invocations.setdefault((tid, track), outcome) != outcome:
                raise ValueError("Conflicting outcomes for one invocation")
            if outcome != "OK":
                if not ((outcome in {"NONZERO", "OS_ERROR"} and rep["verdict"] == "INCONCLUSIVE")
                        or (outcome == "TIMEOUT" and rep.get("error_kind") == "CONTESTANT_WALL_TIMEOUT"
                            and rep["verdict"] == "FAIL")):
                    raise ValueError("Runner outcome contradicts report")
                continue  # No verifier ran. Do not attribute a revision to the interruption.
            if track == "C" and not rep.get("submission_sha256"):
                # summarize_reports permits legacy unbound profiles. Only an
                # invalid submission rejected before grading can lack an artifact here.
                if rep["verdict"] != "INVALID":
                    raise ValueError("Unbound Track C submission")
                continue
            revision = rep.get("verifier_revision", 1)
            contract = (rep["task_format"], rep.get("a1_mode"), revision)
            if (type(revision) is not int or revision < 1
                    or contracts.setdefault((tid, part), contract) != contract):
                raise ValueError("Inconsistent verifier versions")
        codes = {tid: "".join(parts[tid, p] for p in PARTS[tr]) for tid, tr in tasks.items()}
        rows[name].append({"id": name, "outcomes": codes})
    data = {"tasks": tasks, "snapshot_sha256": snapshot.snapshot_sha256}
    if repeated:
        data["rounds"] = [list(group) for group in zip(*rows.values(), strict=True)]
    else:
        data["models"] = [group[0] for group in rows.values()]
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, nargs="?",
                        help="v3Results-compatible JSON (default: bundled v3 scorecard); P/F/I/? per component")
    parser.add_argument("--snapshot", type=Path, help="public snapshot for complete runner outputs")
    parser.add_argument("--run", action="append", metavar="NAME=RUN_ROOT",
                        help="repeat for each configuration; requires --snapshot instead of JSON")
    parser.add_argument("--repeated", action="store_true",
                        help="match each label's first, second, ... fresh run; requires original local logs")
    parser.add_argument("--release", action="store_true",
                        help="rebuild v3 shared and historical contrasts, with Holm and leave-one-track-out checks")
    args = parser.parse_args()
    if args.release:
        if args.input or args.snapshot or args.run or args.repeated:
            parser.error("--release only uses the bundled public data")
        print(json.dumps(release_contrasts(), indent=2, allow_nan=False))
        return
    if args.repeated and not args.run:
        parser.error("--repeated requires --run")
    if args.snapshot or args.run:
        if args.input or not args.snapshot or len(args.run or []) < 2:
            parser.error("use either a scorecard or --snapshot with at least two --run NAME=RUN_ROOT")
        try:
            data = from_runs(args.snapshot, args.run, repeated=args.repeated)
        except (OSError, ValueError, IRValidationError, KeyError, TypeError, AttributeError):
            # Loader errors can include raw report values and local paths.
            parser.error("invalid runner evidence: check snapshot, complete reports, settings, digests and revisions")
    else:
        try:
            data = parse_json_str((args.input or DEFAULT).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, IRValidationError) as exc:
            parser.error(str(exc))
    try:
        report = replication(data) if isinstance(data, dict) and "rounds" in data else audit(data)
    except ValueError as exc:
        parser.error(str(exc))
    if args.run or ("rounds" in data and "snapshot_sha256" in data):
        report["snapshot_sha256"] = data["snapshot_sha256"]
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
