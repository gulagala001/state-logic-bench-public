"""Offline certification for the Rust transactional file patcher task."""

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

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2/c22_rs_transactional_file_patcher"
STARTER = TASK / "starter"
REFERENCE = TASK / "reference"
PROFILES = ("functional", "concurrent", "crash_recovery")
STARTER_FILES = {"Cargo.toml", "src/main.rs", "src/manifest.rs", "src/apply.rs"}
PUBLIC = {
    "task_format": "v2_cli_daemon",
    "track": "C",
    "task_id": "c22_rs_transactional_file_patcher",
    "language": "rust",
    "origin_date": "2026-11-26",
    "family": "transactional_file_patcher",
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
    r"\b(?:lock\w*|mutex\w*|flock|semaphore|fsync|fdatasync|sync_all|atomic_exchange|rename\w*|WAL|journal\w*)\b|锁|原子重命名",
    r"\b(?:threshold\w*|max_in_flight|crash_recovery|wall_seconds|SIGKILL|json|st_blocks)\b|阈值|验证器",
    r"\b\d+(?:\.\d+)?\s*(?:µs|ms|s|seconds?|minutes?|kib|mib|gib|bytes?|%|percent)\b",
    r"```|~~~|^\s*\|.*\|\s*$|^.*\|[ :|-]+\|.*$|^(?: {4}|\t)\S",
], ids=["implementation", "private-grader", "numeric-threshold", "format"])
def test_intent_leaves_design_to_contestant(spoiler):
    intent = (TASK / "intent.md").read_text(encoding="utf-8")
    assert 24 <= len(intent.splitlines()) <= 36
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


def _assert_crash_evidence(report):
    scenarios = get_program_service("transactional_file_patcher").crash_scenarios
    assert len(set(scenarios)) >= 4
    assert report["coverage"] == [f"CRASH_RECOVERY({len(scenarios)}/{len(scenarios)})"]
    details = report["details"]
    assert details["checkpoints"] == list(scenarios)
    assert set(details["interruptions"]) == set(scenarios)
    for scenario, event in details["interruptions"].items():
        assert event["command"] == scenario.split("_", 1)[0]
        assert event["signal"] == "SIGKILL"
        assert 0 < event["changed_paths_observed"] <= event["probed_paths"]


def test_reference_passes_and_scores_jointly():
    reports = []
    for profile in PROFILES:
        report = grade_program_service_task(TASK, REFERENCE, profile=profile)
        _assert_report(report, profile, "PASS")
        reports.append(report)
    assert reports[1]["coverage"] == ["CONCURRENT_SAMPLED(3,max_in_flight=6)"]
    _assert_crash_evidence(reports[2])
    track = summarize_reports(reports, track_c_joint_profiles=DEFAULT_TRACK_C_JOINT_PROFILES)["tracks"]["C"]
    assert track["aggregation_mode"] == "joint_all_profiles"
    assert track["full_snapshot"]["task_count"] == 1
    assert track["full_snapshot"]["family_macro_avg"] == 1.0
    assert set(track["by_profile"]) == set(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert all(p["full_snapshot"]["micro_avg"] == 1.0 for p in track["by_profile"].values())


def test_exported_starter_has_a_sequential_happy_path(tmp_path):
    out = tmp_path / "export"
    export_program_service_task(TASK, out)
    work = tmp_path / "work"
    work.mkdir()
    ctx = ProgramServiceContext(candidate_dir=out, workdir=work, language="rust", deadline=time.monotonic() + 30)
    try:
        bin_path = ctx.build_rust_binary()
        root, state = work / "tree", work / "state"
        root.mkdir()
        (root / "old").write_bytes(b"hello")
        (root / "obsolete").write_bytes(b"")
        (work / "word").write_bytes(b"world")
        (work / "empty").touch()
        manifest = work / "update.tsv"
        # Independent FNV-1a test vectors for ASCII 'hello', 'world' and empty input.
        manifest.write_text("modify\told\ta430d84680aabd0b\t4f59ff5e730c8af3\tword\n"
                            "delete\tobsolete\tcbf29ce484222325\t-\t-\n"
                            "create\tnested/new\t-\tcbf29ce484222325\tempty\n")
        argv = [str(bin_path), "--root", str(root), "--state", str(state)]
        for args in (["init"], ["apply", "--tx", "simple", "--manifest", str(manifest)], ["verify"], ["status"]):
            result = ctx.run_raw([*argv, *args])
            assert result.returncode == 0, result.stderr
        assert result.stdout == "simple\tcommitted\n"
        assert (root / "nested/new").read_bytes() == b""
        assert (root / "old").read_bytes() == b"world"
        assert not (root / "obsolete").exists()
    finally:
        ctx.cleanup()


@pytest.mark.parametrize(("profile", "counterexample"), [
    ("functional", "external drift"),
    ("concurrent", "conflicting concurrent applies must have exactly one winner"),
    ("crash_recovery", "restart left a torn working tree"),
])
def test_starter_is_rejected(profile, counterexample):
    report = grade_program_service_task(TASK, STARTER, profile=profile)
    _assert_report(report, profile, "FAIL")
    assert counterexample in report["error"], report
    if profile == "crash_recovery":
        assert report["details"]["interruptions"]["apply_large_files"]["signal"] == "SIGKILL"


def _mutate(tmp_path, changes):
    project = tmp_path / "mutant"
    shutil.copytree(REFERENCE, project)
    for relative, old, new in changes:
        path = project / relative
        source = path.read_text(encoding="utf-8")
        assert source.count(old) == 1, (relative, old)
        path.write_text(source.replace(old, new), encoding="utf-8")
    return project


_EXISTING_INIT = "        settle(&ws)?;\n        Ok(())"


def test_reference_with_drift_refusing_init_passes_each_profile(tmp_path):
    candidate = _mutate(tmp_path, [("src/apply.rs", _EXISTING_INIT,
                                    "        let (expected, _) = settle(&ws)?;\n        check_tree(&ws, &expected)")])
    for profile in PROFILES:
        _assert_report(grade_program_service_task(TASK, candidate, profile=profile), profile, "PASS")


@pytest.mark.parametrize(("existing_init", "diagnostic"), [
    ('journal::discard(&ws.state.join("base"))?; journal::initialize(&ws, &scan(&ws.root)?)',
     "verify must detect an external edit after re-init"),
    ("let (_, history) = settle(&ws)?; for record in history { journal::discard(&record.dir)?; } Ok(())",
     "re-init changed transaction history"),
    ('Err(io::Error::other("workspace already initialized"))',
     "failed (exit 1)"),
], ids=["blesses-external-drift", "wipes-committed-history", "refuses-clean-reinit"])
def test_reject_destructive_reinit(tmp_path, existing_init, diagnostic):
    candidate = _mutate(tmp_path, [("src/apply.rs", _EXISTING_INIT, existing_init)])
    report = grade_program_service_task(TASK, candidate)
    _assert_report(report, "functional", "FAIL")
    assert diagnostic in report["error"], report


def test_reject_first_init_modifying_working_tree(tmp_path):
    candidate = _mutate(tmp_path, [
        ("src/apply.rs",
         "        journal::initialize(&ws, &scan(&ws.root)?)",
         '        fs::write(ws.root.join("init.log"), b"initialized\\n")?;\n'
         "        journal::initialize(&ws, &scan(&ws.root)?)"),
    ])
    report = grade_program_service_task(TASK, candidate)
    _assert_report(report, "functional", "FAIL")
    assert "init modified the working tree" in report["error"], report


def test_reject_apply_that_ignores_external_drift(tmp_path):
    mutant = _mutate(tmp_path, [
        ("src/apply.rs", "    check_tree(&ws, &before)?;\n    let source", "    let source"),
        ("src/apply.rs", "if checksum(&saved)? != hash {", "if false && checksum(&saved)? != hash {"),
    ])
    report = grade_program_service_task(TASK, mutant)
    _assert_report(report, "functional", "FAIL")
    assert report["error"].startswith("external drift:"), report


def test_reject_writers_without_process_exclusion(tmp_path):
    mutant = _mutate(tmp_path, [("src/lock.rs", "        guard.lock()?;\n", "")])
    report = grade_program_service_task(TASK, mutant, profile="concurrent")
    _assert_report(report, "concurrent", "FAIL")
    # We require a process-level counterexample, not a build failure or timeout.
    assert re.search(r"exactly one winner|failed \(exit|tore the working tree|lost or duplicated a commit|non-serial history",
                     report["error"]), report


def test_reject_interruption_without_durable_undo_data(tmp_path):
    # Keep normal commit and rollback, but leave undo data in disposable
    # preparation instead of publishing a recoverable record before mutation.
    # The transaction becomes recoverable only after the last file is installed.
    mutant = _mutate(tmp_path, [
        ("src/apply.rs", '        let dir = ws.state.join(format!("tx-{sequence}"));\n        fs::rename(&stage, &dir)?;\n        journal::sync_dir(&ws.state)?;\n        Record::load(dir)',
         "        let _ = sequence;\n        Record::load(stage.clone())"),
        ("src/apply.rs", "    record.mark(Phase::Committed)?;\n    journal::discard",
         "    record.mark(Phase::Committed)?;\n"
         "    fs::rename(&record.dir, ws.state.join(format!(\"tx-{}\", history.len())))?;\n"
         "    journal::sync_dir(&ws.state)?;\n"
         "    journal::discard"),
    ])
    report = grade_program_service_task(TASK, mutant, profile="crash_recovery")
    _assert_report(report, "crash_recovery", "FAIL")
    assert report["error"] == "apply_large_files: restart left a torn working tree", report
    assert report["coverage"] == ["CRASH_RECOVERY(0/4)"]
    assert report["details"]["interruptions"]["apply_large_files"]["signal"] == "SIGKILL"


def _slb(*args):
    script = Path(sys.executable).with_name("slb")
    result = subprocess.run([str(script), *map(str, args)], text=True, capture_output=True, timeout=100)
    assert result.returncode == 0, (result.args, result.stdout, result.stderr)
    return json.loads(result.stdout)


@pytest.mark.parametrize("profile", ["concurrent", "crash_recovery"])
def test_slb_grade_profiles(tmp_path, profile):
    saved = tmp_path / "reports" / f"{profile}.json"
    report = _slb("grade", "--task", TASK, "--candidate", REFERENCE, "--profile", profile,
                  "--out", saved, "--fail-on-non-pass")
    _assert_report(report, profile, "PASS")
    assert json.loads(saved.read_bytes()) == report
    if profile == "crash_recovery":
        _assert_crash_evidence(report)
