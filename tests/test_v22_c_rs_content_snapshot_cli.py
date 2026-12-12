"""Offline certification for the Rust content snapshot CLI task."""

import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, _validate_report, summarize_reports
from slb.v2.track_c_program import (
    ProgramServiceContext,
    export_program_service_task,
    grade_program_service_task,
)

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2/c22_rs_content_snapshot_cli"
STARTER = TASK / "starter"
REFERENCE = TASK / "reference"
PROFILES = ("functional", "concurrent", "crash_recovery")
STARTER_FILES = {"Cargo.toml", "src/main.rs", "src/snapshot.rs", "src/store.rs"}
PUBLIC = {
    "task_format": "v2_cli_daemon",
    "track": "C",
    "task_id": "c22_rs_content_snapshot_cli",
    "language": "rust",
    "origin_date": "2026-11-26",
    "family": "content_snapshot_cli",
    "tier": 3,
    "quadrant": "system_tools_lang",
    "required_profiles": list(PROFILES),
    "spec_file": "intent.md",
}


def _assert_exact_export(destination, metadata):
    assert metadata == PUBLIC
    assert {p.relative_to(destination).as_posix() for p in destination.rglob("*")} == {
        *STARTER_FILES, "src", "intent.md", "task_public.json",
    }
    for name in STARTER_FILES:
        assert (destination / name).read_bytes() == (STARTER / name).read_bytes()
    assert (destination / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()
    assert json.loads((destination / "task_public.json").read_bytes()) == PUBLIC


def test_exact_public_export(tmp_path):
    out = tmp_path / "export"
    _assert_exact_export(out, export_program_service_task(TASK, out))


@pytest.mark.parametrize("spoiler", [
    r"\b(?:lock\w*|mutex\w*|flock|semaphore|fsync|fdatasync|sync_all|rename\w*|WAL|journal\w*)\b|锁|原子重命名",
    r"\b(?:threshold\w*|max_in_flight|crash_recovery|wall_seconds|SIGKILL|json|st_blocks)\b|阈值|验证器",
    r"\b\d+(?:\.\d+)?\s*(?:µs|ms|s|seconds?|minutes?|kib|mib|gib|bytes?|%|percent)\b",
    r"```|~~~|^\s*\|.*\|\s*$|^(?: {4}|\t)\S",
], ids=["implementation", "private-grader", "numeric-threshold", "format"])
def test_intent_leaves_design_to_contestant(spoiler):
    intent = (TASK / "intent.md").read_text(encoding="utf-8")
    assert 24 <= len(intent.splitlines()) <= 38
    assert not re.search(spoiler, intent, re.MULTILINE | re.IGNORECASE)


def _assert_report(report, profile, verdict):
    assert report["task_id"] == TASK.name and report["task_format"] == "v2_cli_daemon", report
    assert report["official_eligible"] is False, report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert report["program_profile"] == profile, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        ("PASS", "COMPLETED", 1) if verdict == "PASS" else ("FAIL", "COUNTEREXAMPLE_FOUND", 0)
    ), report
    _validate_report(report, 1)


def test_reference_passes_and_scores_jointly():
    reports = []
    for profile in PROFILES:
        report = grade_program_service_task(TASK, REFERENCE, profile=profile)
        _assert_report(report, profile, "PASS")
        reports.append(report)
    assert reports[1]["coverage"] == ["CONCURRENT_SAMPLED(3,max_in_flight=6)"]
    scenarios = get_program_service("content_snapshot_cli").crash_scenarios
    assert len(set(scenarios)) >= 4
    assert reports[2]["coverage"] == [f"CRASH_RECOVERY({len(scenarios)}/{len(scenarios)})"]
    evidence = reports[2]["details"]
    assert evidence["checkpoints"] == list(scenarios)
    assert set(evidence["interruptions"]) == set(scenarios)
    result = summarize_reports(reports, track_c_joint_profiles=DEFAULT_TRACK_C_JOINT_PROFILES)
    track = result["tracks"]["C"]
    assert track["aggregation_mode"] == "joint_all_profiles"
    assert track["full_snapshot"]["task_count"] == 1
    assert track["full_snapshot"]["family_macro_avg"] == 1.0
    assert set(track["by_profile"]) == set(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert all(p["full_snapshot"]["micro_avg"] == 1.0 for p in track["by_profile"].values())


def test_starter_has_a_sequential_happy_path(tmp_path):
    out = tmp_path / "export"
    export_program_service_task(TASK, out)
    work = tmp_path / "work"
    work.mkdir()
    ctx = ProgramServiceContext(candidate_dir=out, workdir=work, language="rust", deadline=time.monotonic() + 30)
    try:
        bin_path = ctx.build_rust_binary()
        source, dest = work / "input", work / "restored"
        (source / "nested/empty").mkdir(parents=True)
        (source / "nested/data").write_bytes(b"\xff\x00ordinary backup\n")
        argv = [str(bin_path), "--repo", str(work / "repo")]
        for args in (("init",), ("snapshot", "original", source), ("restore", "original", dest), ("verify",)):
            result = ctx.run_raw([*argv, *map(str, args)])
            assert result.returncode == 0, result.stderr
        assert (dest / "nested/data").read_bytes() == (source / "nested/data").read_bytes()
        assert (dest / "nested/empty").is_dir()
        for command in [("forget", "original"), ("prune",), ("verify",)]:
            result = ctx.run_raw([*argv, *command])
            assert result.returncode == 0, result.stderr
    finally:
        ctx.cleanup()


@pytest.mark.parametrize("profile", ["concurrent", "crash_recovery"])
def test_starter_is_rejected(profile):
    report = grade_program_service_task(TASK, STARTER, profile=profile)
    _assert_report(report, profile, "FAIL")
    if profile == "crash_recovery":
        assert "snapshot_publication" in report["details"]["interruptions"], report
        assert "verify" in report["error"] and "invalid snapshot index" in report["error"], report


def _mutate(tmp_path, changes):
    project = tmp_path / "mutant"
    shutil.copytree(REFERENCE, project)
    for relative, old, new in changes:
        path = project / relative
        source = path.read_text(encoding="utf-8")
        assert source.count(old) == 1, (relative, old)
        path.write_text(source.replace(old, new), encoding="utf-8")
    return project


def test_reject_prune_that_deletes_live_chunks(tmp_path):
    mutant = _mutate(tmp_path, [("src/store.rs",
        'if !live.contains(entry.file_name().to_str().unwrap_or_default()) {',
        'if !live.is_empty() || !live.contains(entry.file_name().to_str().unwrap_or_default()) {',
    )])
    report = grade_program_service_task(TASK, mutant, profile="functional")
    _assert_report(report, "functional", "FAIL")
    assert report["details"]["checkpoints"] == ["subfile_sharing", "replay_conflict_and_restore"]
    assert "verify" in report["error"] and "cannot read chunk" in report["error"], report


def test_reject_uncoordinated_repository_writers(tmp_path):
    # Remove only the catalog's writer exclusion: GC is still isolated, so the
    # counterexample must come from competing commits, not a build/GC error.
    mutant = _mutate(tmp_path, [("src/store.rs",
        "        let _catalog = lock::exclusive(&self.pending())?;\n        let mut catalog = self.load()?;\n        if let Some(old)",
        "        let mut catalog = self.load()?;\n        if let Some(old)",
    )])
    report = grade_program_service_task(TASK, mutant, profile="concurrent")
    _assert_report(report, "concurrent", "FAIL")
    assert re.search(r"no snapshot named|conflicting concurrent snapshots",
                     report["error"]), report


def test_reject_crash_during_in_place_catalog_overwrite(tmp_path):
    prefix = (
        "        let (scratch, file) = Scratch::create(&self.pending())?;\n"
        "        let mut out = file;\n"
        "        snapshot::encode(catalog, &mut out)?;\n"
        "        out.sync_all()?;\n"
        "        fs::rename(&scratch.0, self.index())?;\n"
        "        sync_dir(self.root)"
    )
    replacement = (
        "        let mut out = File::create(self.index())?;\n"
        "        snapshot::encode(catalog, &mut out)?;\n"
        "        out.sync_all()?;\n"
        "        sync_dir(self.root)"
    )
    mutant = _mutate(tmp_path, [("src/store.rs", prefix, replacement)])
    report = grade_program_service_task(TASK, mutant, profile="crash_recovery")
    _assert_report(report, "crash_recovery", "FAIL")
    assert report["details"]["checkpoints"] == ["snapshot_stream", "snapshot_many_files"], report
    assert report["details"]["interruptions"]["snapshot_publication"] == "snapshot metadata write observed"
    assert "verify" in report["error"] and "truncated catalog" in report["error"], report


def _slb(*args):
    # Use the installed console script from the same environment as pytest.
    script = Path(sys.executable).with_name("slb")
    result = subprocess.run([str(script), *map(str, args)], text=True, capture_output=True, timeout=100)
    assert result.returncode == 0, (result.args, result.stdout, result.stderr)
    return json.loads(result.stdout)


def test_slb_export_and_grade(tmp_path):
    out = tmp_path / "public"
    metadata = _slb("export", "--task", TASK, "--out", out)
    exported = out / TASK.name
    assert metadata.pop("export_dir") == str(exported.resolve())
    _assert_exact_export(exported, metadata)
    saved = tmp_path / "reports/reference.json"
    report = _slb("grade", "--task", TASK, "--candidate", REFERENCE, "--out", saved, "--fail-on-non-pass")
    _assert_report(report, "functional", "PASS")
    assert json.loads(saved.read_bytes()) == report
