#!/usr/bin/env python3
"""Replay the changed v3 delta grades twice, offline. Never run a contestant or edit a release."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from pathlib import Path
import re

from slb.runner import (
    SuiteRunConfig, _ScheduledItem, _check_submission, _discover_scheduled_items, _generation_meta,
    _has_symlink_component,
    _regrade_saved, _stale_grade, _submission_filename, _track_folder_key, _verifier_revision,
)
from slb.sandbox import SandboxConfig
from slb.scoring import _validate_report
from slb.v2._docker_worker import worker_sources
from sync_v3_results import (
    DELTA, PROFILES, ROOT, load_grades, load_snapshot, read_json, score_run, validate_invocations,
)

VAULT = ROOT.parent / "bench-eval-vault"
SOURCE = "v2027.03.0_delta"


def _hash(path: Path) -> str:
    if _has_symlink_component(path):
        raise ValueError(f"Symlink in archived path: {path.name}")
    return sha256(path.read_bytes()).hexdigest()


def worker_hash(track: str) -> str:
    package, entry = ("design_kernels", "track_b_kernel") if track == "B" else ("program_services", "track_c_program")
    sources = worker_sources(package, ROOT / f"src/slb/v2/{entry}.py")
    return sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Job:
    item: _ScheduledItem
    artifact: Path
    seed: int | None
    old: dict
    key: Path
    evidence: dict


def plan(vault: Path) -> tuple[list[Job], dict]:
    source = vault / SOURCE
    cfg = SuiteRunConfig(ROOT / "examples/tasks_v3_0", vault, tracks=("B", "C"), snapshot_path=DELTA)
    items, delta, _ = _discover_scheduled_items(cfg)
    hashes = {track: worker_hash(track) for track in cfg.tracks}
    jobs, inputs, images, rows = [], {}, set(), []
    for manifest in sorted(source.glob("*/protocol.json")):
        run = manifest.parent
        protocol = read_json(manifest)
        grades = load_grades(run)
        policy = validate_invocations(run, protocol, grades, delta)
        rows.append(score_run(protocol, grades, delta, {}, tool_policy=policy))
        inputs[run.name] = _hash(manifest)
        by_key = {(r["task_id"], r.get("program_profile")): r for r in grades if r["track"] in cfg.tracks}
        for base in items:
            for profile in PROFILES if base.track == "C" else (None,):
                item = replace(base, profile=profile)
                old = by_key.pop((item.task_id, profile))
                if not _stale_grade(item, old):
                    continue
                part = _track_folder_key(item.track, profile)
                key = Path(part) / f"{item.task_id}.report.json"
                raw, reviewed = run / "reports" / key, run / "adjudication" / key
                evidence = {"raw_sha256": _hash(raw), "from_revision": old.get("verifier_revision", 1)}
                if reviewed.exists():
                    images.add(old["runner_meta"]["grader_image_id"])
                    evidence["review_sha256"] = _hash(reviewed)
                folder = _track_folder_key(base.track, base.profile)
                filename = _submission_filename(item.track, cfg.track_c_lang, item.task_format, item.language)
                artifact = run / "submissions" / folder / item.task_id / filename
                _check_submission(item, artifact, old["submission_sha256"])
                seed = old["stats"]["seed"] if item.track == "B" else None
                jobs.append(Job(item, artifact, seed, old, run.name / key, evidence))
        if by_key:
            raise ValueError("Unexpected B/C grade")
    # Pin component coverage independently of the registry. The shared startup
    # probe affects every profile of the comment hub, including restarts.
    expected_components = {
        (name, item.task_id, profile)
        for name in inputs for item in items
        for profile in (
            (None,) if item.track == "B" else
            PROFILES if item.task_id == "c30_ts_realtime_collab_comment_thread_hub" else
            ("concurrent",) if item.task_id == "c30_rs_serde_fenced_job_scheduler_daemon" else
            ("functional",)
        )
    }
    if len(jobs) != len(expected_components) or {
        (j.key.parts[0], j.item.task_id, j.item.profile) for j in jobs
    } != expected_components:
        raise ValueError("Incomplete or unexpected B/C replay components")
    # Do not accept a partial cohort or silently change the historical baseline.
    frozen = read_json(ROOT / "web/src/data/v3Results.json")
    expected = [dict(row, carry=None) for row in frozen["models"]]
    if sorted(rows, key=lambda r: (-r["passed"], r["id"])) != expected or len(images) != 1 or not jobs:
        raise ValueError("Historical cohort, results or adjudication image mismatch")
    info = {"delta": delta.snapshot_sha256, "protocols": inputs, "worker_sha256": hashes,
            "grader_image_id": images.pop(), "jobs": {str(j.key): j.evidence for j in jobs}}
    return jobs, info


def save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2)
        out.write("\n")


def serial_control(jobs: list[Job], info: dict, task: str) -> tuple[list[Job], dict]:
    """Take the entire task cohort, never select a submission by its outcome."""
    selected = [j for j in jobs if j.item.task_id == task]
    if not selected or {j.key.parts[0] for j in selected} != set(info["protocols"]):
        raise ValueError("Serial control requires a changed task across the entire cohort")
    return selected, dict(info, serial_control=task, jobs={str(j.key): j.evidence for j in selected})


def execute(dest: Path, jobs: list[Job], info: dict) -> None:
    sandbox = SandboxConfig(mode="docker", image=info["grader_image_id"])
    dest.mkdir(mode=0o700, exist_ok=False)
    save(dest / "plan.json", info)

    def grade(job: Job) -> tuple[str, str]:
        if worker_hash(job.item.track) != info["worker_sha256"][job.item.track]:
            raise ValueError("Grading sources changed during replay")
        result = _regrade_saved(job.item, job.artifact, job.old["submission_sha256"], sandbox,
                                job.old["official_eligible"], seed=job.seed)
        path = dest / str(repeat) / job.key
        save(path, result)
        print(repeat, job.item.task_id, job.old["verdict"], "->", result["verdict"],
              result["termination_reason"], flush=True)
        return str(path.relative_to(dest)), _hash(path)

    reports = {}
    with ThreadPoolExecutor(max_workers=1 if "serial_control" in info else 2) as pool:
        for repeat in (1, 2):
            reports.update(pool.map(grade, jobs))
    save(dest / "complete.json", {"plan": _hash(dest / "plan.json"), "reports": reports})


def validate_grade(job: Job, report: dict) -> None:
    old = job.old
    stats = report.get("stats")
    seed = stats.get("seed") if isinstance(stats, dict) else None
    same = ("task_id", "task_format", "track", "program_profile", "profile", "content_sha256",
            "origin_date", "family", "tier", "quadrant", "submission_sha256", "language")
    if (any(report.get(k) != old.get(k) for k in same)
            or report.get("isolation_mode") != "official_isolated_docker"
            or report.get("official_eligible") is not old["official_eligible"]
            or report.get("policy_overridden") or "runner_meta" in report
            or type(report.get("verifier_revision")) is not int
            or report["verifier_revision"] <= job.evidence["from_revision"]
            or report["verifier_revision"] != _verifier_revision(job.item)
            or (job.seed is not None and (type(seed) is not int or seed != job.seed))):
        raise ValueError(f"Replay identity, revision or policy mismatch for {job.key}")
    _validate_report(report, 0)


def outcome(report: dict) -> tuple:
    # Retain service diagnostics conservatively; do not compare timings or gate traces.
    failure = report.get("counterexample") or {}
    return (report["verdict"], report["termination_reason"], report.get("error_kind"),
            failure.get("gate"), failure.get("scenario"), failure.get("code"),
            report.get("details", {}).get("checkpoints"),
            report.get("error") if report["track"] == "C" and report["verdict"] == "FAIL" else None)


def needs_review(report: dict) -> bool:
    if report["verdict"] == "PASS":
        return report["termination_reason"] != "COMPLETED"
    if report["verdict"] != "FAIL" or report["termination_reason"] != "COUNTEREXAMPLE_FOUND":
        return True
    if report["track"] == "B":
        return report.get("error_kind") != "GATE_FAILED" or not report.get("counterexample")
    if report.get("error_kind"):
        return report["error_kind"] != "BEHAVIOR_FAILED"
    # Legacy reports used COUNTEREXAMPLE_FOUND for launch/build failures.
    # Do not infer a business-rule violation just because both repeats agree.
    non_behavioral = ("Service did not become ready", "Service exited early", "cargo build failed",
                      "go build failed", "command timed out")
    return not report.get("details", {}).get("checkpoints") or (report.get("error") or "").startswith(non_behavioral)


def joint_impact(vault: Path, jobs: list[Job], pairs: dict[Path, list[dict]]) -> list[dict]:
    """Diagnostic only: compare both complete overlays to the adjudicated joint scores in memory."""
    if len(pairs) != len(jobs) or set(pairs) != {job.key for job in jobs}:
        raise ValueError("Incomplete or duplicate replay cohort")
    delta = load_snapshot(DELTA)
    impacts = [{"lost": 0, "gained": 0} for _ in range(2)]
    for name in sorted({j.key.parts[0] for j in jobs}):
        run = vault / SOURCE / name
        protocol = read_json(run / "protocol.json")
        grades = load_grades(run)
        policy = validate_invocations(run, protocol, grades, delta)
        baseline = score_run(protocol, grades, delta, {}, tool_policy=policy)
        selected = {(j.item.task_id, j.item.profile): j for j in jobs if j.key.parts[0] == name}
        if len(selected) != sum(j.key.parts[0] == name for j in jobs):
            raise ValueError("Duplicate task/profile in replay cohort")
        for n, impact in enumerate(impacts):
            overlay = []
            remaining = selected.copy()
            for original in grades:
                job = remaining.pop((original["task_id"], original.get("program_profile")), None)
                if job is None:
                    overlay.append(original)
                    continue
                if job.old != original:
                    raise ValueError("Historical grade changed during replay audit")
                meta = original["runner_meta"]
                generation = _generation_meta(meta)
                overlay.append(dict(pairs[job.key][n], runner_meta=generation))
            if remaining:
                raise ValueError("Unmatched replay grade")
            row = score_run(protocol, overlay, delta, {}, tool_policy=policy)
            if any(row[k] != baseline[k] for k in ("id", "seconds", "tokens", "tokenItems", "officialEligible")):
                raise ValueError("Replay changed contestant provenance or usage")
            for task, old in baseline["outcomes"].items():
                passed = set(row["outcomes"][task]) == {"P"}
                if passed != (set(old) == {"P"}):
                    impact["gained" if passed else "lost"] += 1
    return impacts


def verify(dest: Path, jobs: list[Job], info: dict) -> dict:
    """Check both full passes against a freshly reconstructed plan. Never pick a preferred run."""
    manifest = read_json(dest / "complete.json")
    expected = {str(Path(str(n)) / j.key) for j in jobs for n in (1, 2)}
    if not jobs or len(expected) != 2 * len(jobs) or info["jobs"] != {str(j.key): j.evidence for j in jobs}:
        raise ValueError("Replay jobs do not match the planned cohort")
    actual = {str(p.relative_to(dest)) for p in dest.rglob("*.report.json")}
    if (manifest["plan"] != _hash(dest / "plan.json") or read_json(dest / "plan.json") != info
            or manifest["reports"].keys() != expected or actual != expected):
        raise ValueError("Replay plan changed or coverage incomplete")
    pairs = {}
    changed, unstable, review = [], [], []
    for job in jobs:
        pair = []
        for n in (1, 2):
            path = Path(str(n)) / job.key
            if _hash(dest / path) != manifest["reports"][str(path)]:
                raise ValueError(f"Changed replay report: {path}")
            report = read_json(dest / path)
            validate_grade(job, report)
            pair.append(report)
        pairs[job.key] = pair
        if outcome(pair[0]) != outcome(pair[1]):
            unstable.append(str(job.key))
        if any(r["verdict"] != job.old["verdict"] for r in pair):
            changed.append(str(job.key))
        if any(needs_review(r) for r in pair):
            review.append(str(job.key))
    audit = {"pairs": len(jobs), "unstable": unstable, "changed": changed, "needs_review": review}
    # Raw sensitivity, never a corrected score. Do not turn an interruption into a loss.
    if "serial_control" not in info:
        scorable = all(r["verdict"] in {"PASS", "FAIL"} and r["termination_reason"] in
                       {"COMPLETED", "COUNTEREXAMPLE_FOUND"} for pair in pairs.values() for r in pair)
        audit["raw_joint_sensitivity"] = joint_impact(dest.parent, jobs, pairs) if scorable else None
    return audit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", metavar="EXISTING_VAULT_FOLDER")
    mode.add_argument("--execute", metavar="NEW_VAULT_FOLDER", help="default: read-only preflight")
    parser.add_argument("--serial-control", metavar="TASK", help="diagnostic only: both passes, all models, one worker")
    args = parser.parse_args()

    def prepare():
        jobs, info = plan(VAULT)
        return serial_control(jobs, info, args.serial_control) if args.serial_control else (jobs, info)

    jobs, info = prepare()
    print(len(jobs), "changed grades; two passes; image", info["grader_image_id"], flush=True)
    name = args.execute or args.verify
    if name is None:
        return
    if not re.fullmatch(r"v2027[.]03[.]0_replay_[a-zA-Z0-9_-]+", name):
        parser.error("Expected a v2027.03.0_replay_NAME directory")
    if args.execute:
        execute(VAULT / name, jobs, info)
        jobs, info = prepare()
    audit = verify(VAULT / name, jobs, info)
    print({k: len(v) if k in ("unstable", "changed", "needs_review") else v for k, v in audit.items()})
    if audit["unstable"] or audit["needs_review"] or audit["changed"]:
        raise SystemExit("Review required; do not publish replay results")


if __name__ == "__main__":
    main()
