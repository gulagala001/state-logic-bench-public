"""Offline certification for a local cron supervisor.

Domain anchors: kubernetes/kubernetes#107827 (Forbid overlap failure) and
#79995 (oldest-first backfill). This task adds worker-lease handoff to that
scheduling problem; it does not claim exactly-once external side effects.
"""

import json
import re
import selectors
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

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2/c22_go_fenced_cron_supervisor"
STARTER = TASK / "starter"
REFERENCE = TASK / "reference"
ALTERNATE = REFERENCE / "alternate"
PROFILES = ("functional", "concurrent", "crash_recovery")
STARTER_FILES = {"go.mod", "main.go", "runner.go", "store.go"}
PUBLIC = {
    "task_format": "v2_cli_daemon",
    "track": "C",
    "task_id": TASK.name,
    "language": "go",
    "origin_date": "2026-11-26",
    "family": "fenced_cron_supervisor",
    "tier": 3,
    "quadrant": "system_tools_lang",
    "required_profiles": list(PROFILES),
    "spec_file": "intent.md",
}


def _slb(*args):
    script = Path(sys.executable).with_name("slb")
    result = subprocess.run([str(script), *map(str, args)], text=True, capture_output=True, timeout=100)
    assert result.returncode == 0, (result.args, result.stdout, result.stderr)
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    out = tmp_path_factory.mktemp("public")
    metadata = _slb("export", "--task", TASK, "--out", out)
    destination = out / TASK.name
    assert metadata.pop("export_dir") == str(destination.resolve())
    assert metadata == PUBLIC
    assert (destination / "go.mod").read_text().split() == ["module", "fenced-cron-supervisor", "go", "1.22"]
    entries = {p.relative_to(destination).as_posix(): p for p in destination.rglob("*")}
    assert set(entries) == {*STARTER_FILES, "intent.md", "task_public.json"}
    assert all(p.is_file() and not p.is_symlink() for p in entries.values())
    for name in STARTER_FILES:
        assert entries[name].read_bytes() == (STARTER / name).read_bytes()
    assert entries["intent.md"].read_bytes() == (TASK / "intent.md").read_bytes()
    assert json.loads(entries["task_public.json"].read_bytes()) == PUBLIC
    return destination


def test_public_export_and_intent_are_free_of_solution_and_grader_details(exported):
    intent = (exported / "intent.md").read_text(encoding="utf-8")
    spec = get_program_service(PUBLIC["family"])
    private = (
        r"\b(?:locks?|locking|lockfiles?|mutex\w*|flock|O_EXCL|fsync|sync_all|WAL|journal\w*|"
        r"rename\w*|threshold\w*|SIGKILL|crash_recovery|max_in_flight|max_wall_seconds|checkpoints?)\b"
        r"|\b\d+\s*(?:ms|seconds?|minutes?|bytes?)\b|```|^\s*\|.*\|\s*$"
    )
    assert not re.search(private, intent, re.MULTILINE | re.IGNORECASE)
    names = (*spec.crash_scenarios, "program_service_spec", "fenced_cron_supervisor.py", "alternate")
    public_text = "\n".join(p.read_text(encoding="utf-8") for p in exported.iterdir())
    assert not any(name in public_text for name in names)


def test_exported_starter_has_a_sequential_workflow(exported, tmp_path):
    ctx = ProgramServiceContext(
        candidate_dir=exported, workdir=tmp_path, language="go", deadline=time.monotonic() + 50,
    )
    try:
        binary = ctx.build_go_binary()

        def call(command, *args):
            result = ctx.run_raw([str(binary), command, "--state", str(tmp_path / "cron state"), *args])
            assert result.returncode == 0, (result.args, result.stderr)
            return json.loads(result.stdout)

        job = ("--job-id", "finance:ledger refresh")
        target = (*job, "--run-id", "107", "--worker", "worker α")
        assert call("register", *job, "--now-ms", "100", "--interval-ms", "7", "--lease-ttl-ms", "5") == {"ok": True}
        assert call("tick", "--now-ms", "107") == {"created": 1}
        lease = call("acquire", *target, "--now-ms", "107")
        assert lease["status"] == "leased" and lease["worker"] == "worker α" and lease["token"] > 0
        assert lease["lease_until_ms"] == 112
        credential = (*target, "--token", str(lease["token"]))
        renewed = call("heartbeat", *credential, "--now-ms", "109")
        assert renewed == {**lease, "lease_until_ms": 114}
        done = call("complete", *credential, "--now-ms", "110")
        assert done == {**renewed, "status": "completed"}
        assert call("inspect", *job)["runs"] == [done]
        assert call("verify") == {"ok": True}
    finally:
        ctx.cleanup()


def _assert_report(report, profile, verdict):
    assert report["task_id"] == TASK.name and report["task_format"] == "v2_cli_daemon", report
    assert report["track"] == "C" and report["language"] == "go", report
    assert report["official_eligible"] is False, report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert report["program_profile"] == profile, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        ("PASS", "COMPLETED", 1) if verdict == "PASS" else ("FAIL", "COUNTEREXAMPLE_FOUND", 0)
    ), report
    _validate_report(report, 1)


def _assert_passes_all_profiles(reports):
    for profile, report in zip(PROFILES, reports, strict=True):
        _assert_report(report, profile, "PASS")
        assert report["details"]["checkpoints"], report
    functional, concurrent, crash = reports
    spec = get_program_service(PUBLIC["family"])
    scenarios = spec.crash_scenarios
    assert functional["coverage"] == [f'SAMPLED({len(functional["details"]["checkpoints"])})']
    assert concurrent["coverage"] == [
        f'CONCURRENT_SAMPLED({len(concurrent["details"]["checkpoints"])},max_in_flight={spec.max_in_flight})'
    ]
    assert len(set(scenarios)) >= 4 and crash["coverage"] == [f"CRASH_RECOVERY({len(scenarios)}/{len(scenarios)})"]
    evidence = crash["details"]
    assert set(scenarios) <= set(evidence["checkpoints"])
    _assert_crash_evidence(evidence, scenarios)
    summary = summarize_reports(reports, track_c_joint_profiles=DEFAULT_TRACK_C_JOINT_PROFILES)["tracks"]["C"]
    assert summary["aggregation_mode"] == "joint_all_profiles"
    assert summary["full_snapshot"]["task_count"] == 1
    assert summary["full_snapshot"]["family_macro_avg"] == 1.0
    assert set(summary["by_profile"]) == set(DEFAULT_TRACK_C_JOINT_PROFILES)


def test_reference_passes_all_profiles_via_slb_grade(tmp_path):
    reports = []
    for profile in PROFILES:
        target = tmp_path / "reports" / f"{profile}.json"
        report = _slb(
            "grade", "--task", TASK, "--candidate", REFERENCE, "--profile", profile,
            "--out", target, "--fail-on-non-pass",
        )
        assert json.loads(target.read_bytes()) == report
        reports.append(report)
    _assert_passes_all_profiles(reports)


def test_independent_reference_passes_all_profiles():
    _assert_passes_all_profiles([grade_program_service_task(TASK, ALTERNATE, profile=p) for p in PROFILES])


def _mutate(tmp_path, filename, old, new, *further_edits):
    project = tmp_path / "mutant"
    shutil.copytree(REFERENCE, project, ignore=shutil.ignore_patterns("alternate"))
    path = project / filename
    source = path.read_text(encoding="utf-8")
    for before, after in ((old, new), *further_edits):
        assert source.count(before) == 1, (filename, before)
        source = source.replace(before, after)
    path.write_text(source, encoding="utf-8")
    return project


def test_reference_reclaims_interrupted_staging_and_rejects_corrupt_store(tmp_path):
    # Storage-specific regression for the canonical implementation; the grader
    # and the independent reference do not rely on this layout.
    ctx = ProgramServiceContext(
        candidate_dir=REFERENCE, workdir=tmp_path, language="go", deadline=time.monotonic() + 50,
    )
    try:
        binary = ctx.build_go_binary()
        state = tmp_path / "scratch-regression"

        def argv(command, *args):
            return [str(binary), command, "--state", str(state), *args]

        registered = ctx.run_raw(argv("register", "--job-id", "compactor", "--now-ms", "0",
                                      "--interval-ms", "5", "--lease-ttl-ms", "2"))
        assert registered.returncode == 0, registered.stderr
        before = set(state.iterdir())
        proc = ctx.spawn(argv("tick", "--now-ms", "5", "--debug-pause-ms", "10000"))
        try:
            with selectors.DefaultSelector() as poll:
                poll.register(proc.stderr, selectors.EVENT_READ)
                assert poll.select(timeout=min(5, ctx.remaining())), "missing prepublication marker"
                assert proc.stderr.readline().strip() == "debug-pause"
            staging = set(state.iterdir()) - before
            assert staging, "reference never staged the write on disk"
            assert ctx.sigkill(proc) and proc.returncode == -signal.SIGKILL
        finally:
            if proc.poll() is None:
                ctx.sigkill(proc)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                pipe.close()

        result = ctx.run_raw(argv("verify"))
        assert result.returncode == 0 and json.loads(result.stdout) == {"ok": True}, result.stderr
        assert not any(p.exists() for p in staging), "abandoned staging files were not reclaimed"
        recovered = ctx.run_raw(argv("inspect", "--job-id", "compactor"))
        assert recovered.returncode == 0 and json.loads(recovered.stdout)["runs"] == [], recovered.stderr

        (manifest,) = [p for p in before if p.suffix == ".json"]
        manifest.write_text('{"unexpected":', encoding="utf-8")
        result = ctx.run_raw(argv("verify"))
        assert result.returncode > 0 and result.stderr.strip(), result
        further_write = ctx.run_raw(argv("tick", "--now-ms", "5"))
        assert further_write.returncode > 0 and manifest.read_text() == '{"unexpected":', further_write
    finally:
        ctx.cleanup()


@pytest.mark.parametrize("project", (REFERENCE, ALTERNATE), ids=("snapshot", "journal"))
def test_lease_arithmetic_at_clock_limit(project, tmp_path):
    ctx = ProgramServiceContext(
        candidate_dir=project, workdir=tmp_path, language="go", deadline=time.monotonic() + 50,
    )
    try:
        binary = ctx.build_go_binary()
        state = tmp_path / "time limit"

        def call(command, *args, ok=True):
            result = ctx.run_raw([str(binary), command, "--state", str(state), *map(str, args)])
            if not ok:
                assert result.returncode > 0 and result.stderr.strip(), result
                return None
            assert result.returncode == 0, result
            return json.loads(result.stdout)

        top = 2**63 - 1
        job = ("--job-id", "limit")
        assert call("register", *job, "--now-ms", top - 20,
                    "--interval-ms", 4, "--lease-ttl-ms", 8) == {"ok": True}
        assert call("tick", "--now-ms", top - 11) == {"created": 2}
        target = (*job, "--run-id", top - 16, "--worker", "primary")
        lease = call("acquire", *target, "--now-ms", top - 10)
        credential = (*target, "--token", lease["token"])
        assert call("heartbeat", *credential, "--now-ms", top - 8)["lease_until_ms"] == top
        call("heartbeat", *credential, "--now-ms", top - 7, ok=False)  # expiry overflow
        call("complete", *credential, "--now-ms", top - 9, ok=False)  # clock regression
        call("complete", *credential, "--now-ms", top, ok=False)      # exact expiry
        assert call("complete", *credential, "--now-ms", top - 1)["status"] == "completed"
        call("acquire", *job, "--run-id", top - 12, "--worker", "next", "--now-ms", top, ok=False)
        assert call("tick", "--now-ms", top) == {"created": 3}
        assert [run["run_id"] for run in call("inspect", *job)["runs"]] == [
            top - 16, top - 12, top - 8, top - 4, top,
        ]
        assert call("verify") == {"ok": True}
    finally:
        ctx.cleanup()


def test_rejects_stale_token_even_for_the_same_worker(tmp_path):
    mutant = _mutate(tmp_path, "runner.go",
                     "if r.Worker != o.worker || o.token <= 0 || r.Token != o.token {",
                     "if r.Worker != o.worker || o.token <= 0 {")
    report = grade_program_service_task(TASK, mutant, profile="functional")
    _assert_report(report, "functional", "FAIL")
    _assert_invariant(report, "stale ownership: heartbeat with superseded token")


def test_rejects_reports_at_expiry_before_takeover(tmp_path):
    mutant = _mutate(tmp_path, "runner.go",
                     'if o.now >= r.Until {\n\t\treturn errors.New("lease has expired")\n\t}',
                     "")
    report = grade_program_service_task(TASK, mutant, profile="functional")
    _assert_report(report, "functional", "FAIL")
    _assert_invariant(report, "lease expiry: heartbeat at deadline")


def test_rejects_bypassing_oldest_first(tmp_path):
    mutant = _mutate(tmp_path, "runner.go",
                     "if j.Forbid && !j.isOldestUnfinished(idx) {", "if j.Forbid && idx == 0 {")
    report = grade_program_service_task(TASK, mutant, profile="functional")
    _assert_report(report, "functional", "FAIL")
    _assert_invariant(report, "job overlap: older pending run")


def _assert_invariant(report, label):
    assert label in report["error"].lower(), report


def _assert_crash_evidence(evidence, scenarios):
    assert set(evidence["interruptions"]) == set(scenarios), evidence
    assert evidence["real_sigkill_count"] == evidence["settled_sigkill_count"] == len(scenarios), evidence
    assert evidence["settled_scenarios"] == list(scenarios), evidence
    for interruption in evidence["interruptions"].values():
        assert interruption["signal"] == "SIGKILL" and interruption["returncode"] == -signal.SIGKILL, evidence
        assert interruption["marker"] == "debug-pause", evidence
    commands = {item["command"] for item in evidence["interruptions"].values()}
    assert {"tick", "acquire", "complete"} <= commands, evidence


def test_rejects_locking_only_the_write_not_the_transaction(tmp_path):
    # Keep atomic publication and serialize filesystem writes. This mutant
    # makes the decision from a stale view before entering the critical section.
    guard = (
        "\tlock, err := openLock(dir)\n"
        "\tif err != nil {\n\t\treturn nil, fmt.Errorf(\"lock state: %w\", err)\n\t}\n"
        "\tdefer lock.Close()\n"
        "\tif err := cleanupScratch(dir); err != nil {\n"
        "\t\treturn nil, fmt.Errorf(\"clean abandoned snapshot: %w\", err)\n\t}\n"
    )
    mutant = _mutate(tmp_path, "store.go", guard, "", ("\tdb.Clock = o.now", guard + "\tdb.Clock = o.now"))
    report = grade_program_service_task(TASK, mutant, profile="concurrent")
    _assert_report(report, "concurrent", "FAIL")
    _assert_invariant(report, "exactly one")


def test_rejects_torn_in_place_publication(tmp_path):
    setup = (
        '\tf, err := os.CreateTemp(dir, scratchPrefix+"*")\n'
        '\tif err != nil {\n\t\treturn err\n\t}\n'
        '\tscratch := f.Name()\n\tdefer os.Remove(scratch)\n\tdefer f.Close()\n'
    )
    direct = (
        '\tf, err := os.Create(path)\n'
        '\tif err != nil {\n\t\treturn err\n\t}\n'
        '\tdefer f.Close()\n'
        '\tif _, err := f.WriteString(`{"state":`); err != nil {\n\t\treturn err\n\t}\n'
        '\tif o.pauseSet {\n\t\tif err := debugPause(o.pause); err != nil {\n\t\t\treturn err\n\t\t}\n\t}\n'
        '\tif _, err := f.Seek(0, io.SeekStart); err != nil {\n\t\treturn err\n\t}\n'
    )
    publish = (
        '\tif o.pauseSet {\n\t\tif err := debugPause(o.pause); err != nil {\n\t\t\treturn err\n\t\t}\n\t}\n'
        '\tif err := os.Rename(scratch, path); err != nil {\n\t\treturn err\n\t}\n'
    )
    mutant = _mutate(tmp_path, "store.go", setup, direct, (publish, ""))
    report = grade_program_service_task(TASK, mutant, profile="crash_recovery")
    _assert_report(report, "crash_recovery", "FAIL")
    assert report["details"]["real_sigkill_count"] == 1, report
    _assert_invariant(report, "crash corruption: tick_publication must preserve the pre-publication store")
    _assert_invariant(report, "read state: decode snapshot")
    assert report["details"]["settled_sigkill_count"] == 0, report


@pytest.mark.parametrize(("profile", "diagnostic"), [
    ("functional", "stale ownership: heartbeat with superseded token"),
    ("concurrent", "claim contention"),
    ("crash_recovery", "crash corruption: tick_publication must preserve the pre-publication store"),
])
def test_starter_is_rejected(profile, diagnostic):
    report = grade_program_service_task(TASK, STARTER, profile=profile)
    _assert_report(report, profile, "FAIL")
    _assert_invariant(report, diagnostic)
    if profile == "crash_recovery":
        assert report["details"]["real_sigkill_count"] == 1, report
        assert report["details"]["settled_sigkill_count"] == 0, report
