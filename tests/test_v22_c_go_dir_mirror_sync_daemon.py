"""Offline, black-box certification of the Go directory mirror task."""

import json
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, _validate_report, summarize_reports
from slb.v2.track_c_program import ProgramServiceContext, grade_program_service_task

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2/c22_go_dir_mirror_sync_daemon"
STARTER = TASK / "starter"
REFERENCE = TASK / "reference"
PROFILES = ("functional", "concurrent", "crash_recovery")
STARTER_FILES = {"go.mod", "main.go", "mirror.go"}
PUBLIC = {
    "task_format": "v2_cli_daemon",
    "track": "C",
    "task_id": TASK.name,
    "language": "go",
    "origin_date": "2026-11-26",
    "family": "dir_mirror_sync_daemon",
    "tier": 3,
    "quadrant": "system_tools_lang",
    "required_profiles": list(PROFILES),
    "spec_file": "intent.md",
}


def _slb(*args, exit_code=0):
    # Use the console script installed alongside this pytest, not another slb on PATH.
    script = Path(sys.executable).with_name("slb")
    result = subprocess.run([str(script), *map(str, args)], text=True, capture_output=True, timeout=100)
    assert result.returncode == exit_code, (result.args, result.stdout, result.stderr)
    return json.loads(result.stdout)


def test_public_export_contains_only_intent_and_prototype(tmp_path):
    out = tmp_path / "public"
    metadata = _slb("export", "--task", TASK, "--out", out)
    public = out / TASK.name
    assert metadata.pop("export_dir") == str(public.resolve())
    assert metadata == PUBLIC
    assert {p.relative_to(public).as_posix() for p in public.rglob("*")} == {
        *STARTER_FILES, "intent.md", "task_public.json",
    }
    for name in STARTER_FILES:
        assert (public / name).read_bytes() == (STARTER / name).read_bytes()
    assert json.loads((public / "task_public.json").read_bytes()) == PUBLIC
    intent = (public / "intent.md").read_text(encoding="utf-8")
    assert intent == (TASK / "intent.md").read_text(encoding="utf-8")
    assert not re.search(
        r"\b(?:flock|mutex|semaphore|fsync|renameat|WAL|journal|SIGKILL|"
        r"crash_recovery|max_in_flight|max_wall_seconds|program_service_spec|pending\.json)\b"
        r"|\b\d+\s*(?:ms|seconds?|mib)\b|```",
        intent, re.IGNORECASE,
    )
    assert all(not p.is_symlink() for p in public.iterdir())


def _report(report, profile, verdict):
    assert (report["task_id"], report["task_format"], report["language"], report["track"]) == (
        TASK.name, "v2_cli_daemon", "go", "C",
    ), report
    assert report["official_eligible"] is False, report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert report["program_profile"] == profile, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        ("PASS", "COMPLETED", 1) if verdict == "PASS" else ("FAIL", "COUNTEREXAMPLE_FOUND", 0)
    ), report
    _validate_report(report, 1)


def _crash_evidence(report):
    scenarios = get_program_service("dir_mirror_sync_daemon").crash_scenarios
    assert len(set(scenarios)) >= 4
    assert report["coverage"] == [f"CRASH_RECOVERY({len(scenarios)}/{len(scenarios)})"]
    details = report["details"]
    assert details["checkpoints"] == list(scenarios), details
    assert set(details["interruptions"]) == set(scenarios), details
    for observation in details["interruptions"].values():
        assert observation["returncode"] == -signal.SIGKILL, observation
        assert observation["pid"] > 0, observation


@pytest.mark.parametrize("candidate", [REFERENCE, REFERENCE / "independent"], ids=["redo-plan", "independent"])
def test_positive_implementations_pass_joint_scoring(candidate):
    reports = []
    for profile in PROFILES:
        report = grade_program_service_task(TASK, candidate, profile=profile)
        _report(report, profile, "PASS")
        reports.append(report)
    _crash_evidence(reports[-1])
    assert len(reports[1]["details"]["checkpoints"]) >= 2, reports[1]
    result = summarize_reports(reports, track_c_joint_profiles=DEFAULT_TRACK_C_JOINT_PROFILES)
    track = result["tracks"]["C"]
    assert track["aggregation_mode"] == "joint_all_profiles"
    assert track["full_snapshot"]["task_count"] == 1
    assert track["full_snapshot"]["family_macro_avg"] == 1.0
    assert set(track["by_profile"]) == set(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert all(p["full_snapshot"]["micro_avg"] == 1.0 for p in track["by_profile"].values())


def test_starter_builds_and_runs_all_four_commands(tmp_path):
    argv = []
    for name in ("left", "right", "meta"):
        directory = tmp_path / name
        directory.mkdir()
        argv.extend((f"--{name}", str(directory)))
    payload = b"ordinary file with binary bytes: \x00\xff\n"
    (tmp_path / "left" / "example").write_bytes(payload)
    ctx = ProgramServiceContext(candidate_dir=STARTER, workdir=tmp_path, language="go",
                                deadline=time.monotonic() + 30)
    try:
        binary = str(ctx.build_go_binary())
        for command in ("init", "sync", "status", "verify"):
            result = ctx.run_raw([binary, *argv, command])
            assert result.returncode == 0, result.stderr
        assert (tmp_path / "right" / "example").read_bytes() == payload
    finally:
        ctx.cleanup()


@pytest.mark.parametrize("profile", PROFILES)
def test_starter_is_rejected(profile):
    report = grade_program_service_task(TASK, STARTER, profile=profile)
    _report(report, profile, "FAIL")
    assert "build failed" not in report["error"], report


def _mutate(tmp_path, changes):
    project = tmp_path / "mutant"
    shutil.copytree(REFERENCE, project, ignore=shutil.ignore_patterns("independent"))
    for relative, old, new in changes:
        path = project / relative
        source = path.read_text(encoding="utf-8")
        assert source.count(old) == 1, (relative, old)
        path.write_text(source.replace(old, new), encoding="utf-8")
    return project


def test_reject_resurrecting_a_deleted_path(tmp_path):
    mutant = _mutate(tmp_path, [("sync.go", "case l == r:\n", """case l == "" && r == old:
            set(name, r)
        case l == r:
""")])
    report = grade_program_service_task(TASK, mutant, profile="functional")
    _report(report, "functional", "FAIL")
    assert re.search(r"delet|resurrect|unexpected path", report["error"], re.I), report


def test_reject_silent_loss_of_concurrent_edit(tmp_path):
    mutant = _mutate(tmp_path, [("sync.go", "\t\t\t\tset(c.Copy, r)\n", "\t\t\t\tc.Copy = \"\"\n")])
    report = grade_program_service_task(TASK, mutant, profile="functional")
    _report(report, "functional", "FAIL")
    assert "conflict" in report["error"].lower(), report


def test_reject_unisolated_transaction(tmp_path):
    # All processes still open the same existing lock file; they no longer exclude each other.
    mutant = _mutate(tmp_path, [("lock.go", "syscall.LOCK_EX", "syscall.LOCK_UN")])
    report = grade_program_service_task(TASK, mutant, profile="concurrent")
    _report(report, "concurrent", "FAIL")
    assert re.search(r"(while|before|in.progress|isolat|early|overlap|serializ)", report["error"], re.I), report


def test_reject_in_place_payload_overwrite(tmp_path):
    mutant = _mutate(tmp_path, [
        ("state.go", '\t\tp.pauseAt("write")\n', ""),
        ("sync.go", """return true, writeAtomic(dest, leaf, scratch, 0644, func(out io.Writer) error {
		return copyChecked(out, in, op.Put)
	})""", """out, err := regular(dest, leaf, syscall.O_WRONLY|syscall.O_CREAT|syscall.O_TRUNC, 0644)
        if err != nil { return false, err }
        defer out.Close()
        _, err = io.CopyN(out, in, 17)
        if err != nil && !errors.Is(err, io.EOF) { return false, err }
        p.pauseAt("write")
        if _, err := io.Copy(out, in); err != nil { return false, err }
        if err := out.Sync(); err != nil { return false, err }
        return true, dest.Sync()"""),
    ])
    report = grade_program_service_task(TASK, mutant, profile="crash_recovery")
    _report(report, "crash_recovery", "FAIL")
    assert re.search(r"partial|torn|whole|atomic", report["error"], re.I), report


def test_reject_publish_without_durable_recovery_intent(tmp_path):
    # A pending plan exists in RAM and all payloads are staged. A killed writer
    # cannot use either to recover an edit overwritten by its first publication.
    mutant = _mutate(tmp_path, [("sync.go", "return p.savePlan(t)", 'p.pauseAt("write")\n\treturn nil')])
    report = grade_program_service_task(TASK, mutant, profile="crash_recovery")
    _report(report, "crash_recovery", "FAIL")
    assert re.search(r"conflict|recover|draft|content|tree", report["error"], re.I), report


@pytest.mark.parametrize("profile", PROFILES)
def test_slb_grade_cli(profile, tmp_path):
    saved = tmp_path / "reports" / f"{profile}.json"
    report = _slb("grade", "--task", TASK, "--candidate", REFERENCE,
                  "--profile", profile, "--out", saved, "--fail-on-non-pass")
    _report(report, profile, "PASS")
    assert json.loads(saved.read_bytes()) == report
    if profile == "crash_recovery":
        _crash_evidence(report)
