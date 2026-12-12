"""Offline v3 Track C gate using real Uvicorn, process signals, and executor HTTP."""

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.sandbox import SandboxConfig, check_docker_available
from slb.v2.track_c_program import ProgramServiceTaskBundle, grade_program_service_task

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v3_0/c30_py_fastapi_agent_approval_gateway"
PROFILES = ("functional", "concurrent", "crash_recovery")
REFERENCES = ("reference_a", "reference_b")
CRASH = ("committed_reply_lost", "paused_approved_work")
STARTER_FILES = {"app.py", "main.py", "store.py", "executor_client.py"}


def _grade(candidate, profile, *, max_wall_seconds=None):
    report = grade_program_service_task(TASK, candidate, profile=profile, max_wall_seconds=max_wall_seconds)
    assert report["program_profile"] == profile
    assert report["official_eligible"] is False
    return report


def _counterexample(report, message):
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        "FAIL", 0, "COUNTEREXAMPLE_FOUND",
    ), report
    assert message in report["error"], report


def _signals(report, scenario):
    return [event["signal"] for event in report["details"]["interruptions"][scenario]]


def test_metadata_registry_and_leak_free_cli_export(tmp_path):
    task = ProgramServiceTaskBundle.load(TASK)
    assert task.required_profiles == PROFILES
    assert task.max_wall_seconds == 90.0
    assert get_program_service(task.program_service_spec).crash_scenarios == CRASH
    assert 18 <= len((TASK / "intent.md").read_text().splitlines()) <= 26

    dest = tmp_path / "contestant"
    subprocess.run(
        [str(Path(sys.executable).with_name("slb")), "export", "--task", str(TASK),
         "--track", "C", "--out", str(dest)],
        cwd=ROOT, capture_output=True, text=True, check=True, timeout=10,
    )
    assert {p.name for p in dest.iterdir()} == {TASK.name}
    public = dest / TASK.name
    assert {p.relative_to(public).as_posix() for p in public.rglob("*")} == STARTER_FILES | {
        "intent.md", "task_public.json",
    }
    assert json.loads((public / "task_public.json").read_text()) == {
        "task_id": TASK.name, "task_format": "v2_cli_daemon", "track": "C", "language": "python",
        "origin_date": "2026-12-09", "family": "agent_tool_approval_gateway", "tier": 3,
        "quadrant": "business_collab_server", "required_profiles": list(PROFILES), "spec_file": "intent.md",
    }
    for name in STARTER_FILES:
        assert (public / name).read_bytes() == (TASK / "starter" / name).read_bytes()
    assert (public / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()


@pytest.fixture(scope="module")
def qualification_reports():
    # Each grader run has its own persistent data, process group and executor.
    # Stagger the profiles within a sweep, but run independent trees in parallel.
    implementations = {name: PROFILES for name in REFERENCES}
    implementations["starter"] = ("concurrent", "crash_recovery")
    get_program_service(ProgramServiceTaskBundle.load(TASK).program_service_spec)

    def sweep(name):
        # The starter never reconciles. Keep its negative control short without
        # imposing a private recovery deadline on the qualification runs.
        return {
            profile: _grade(
                TASK / name, profile,
                max_wall_seconds=10 if (name, profile) == ("starter", "crash_recovery") else None,
            )
            for profile in implementations[name]
        }

    with ThreadPoolExecutor(max_workers=len(implementations)) as pool:
        return dict(zip(implementations, pool.map(sweep, implementations), strict=True))


@pytest.mark.parametrize("implementation", REFERENCES)
@pytest.mark.parametrize(("profile", "coverage"), [
    ("functional", "SAMPLED(5)"),
    ("concurrent", "CONCURRENT_SAMPLED(3,max_in_flight=8)"),
    ("crash_recovery", "CRASH_RECOVERY(2/2)"),
])
def test_both_references_pass_every_profile(qualification_reports, implementation, profile, coverage):
    report = qualification_reports[implementation][profile]
    assert (report["verdict"], report["score"], report["termination_reason"]) == ("PASS", 1, "COMPLETED"), (
        report.get("error"), report["details"],
    )
    assert report["coverage"] == [coverage]
    if profile == "functional":
        assert "live_lost_reply" in report["details"]["checkpoints"]
    if profile == "crash_recovery":
        assert report["details"]["checkpoints"] == list(CRASH)
        assert _signals(report, CRASH[0]) == ["SIGKILL"]
        assert _signals(report, CRASH[1]) == ["SIGSTOP", "SIGCONT", "SIGKILL"]


def test_starter_fails_concurrent_cleanly(qualification_reports):
    report = qualification_reports["starter"]["concurrent"]
    # The prototype can lose the decision race; otherwise it strands the 503 backlog.
    _counterexample(report, "")
    assert any(reason in report["error"] for reason in (
        "incompatible receipts", "external effects differ", "executor received unauthorized work",
        "outage backlog after executor recovery",
    )), report


def test_starter_fails_after_real_sigkill(qualification_reports):
    report = qualification_reports["starter"]["crash_recovery"]
    _counterexample(report, "lost reply: restarted lookup")
    assert report["coverage"] == ["CRASH_RECOVERY(0/2)"]
    assert _signals(report, CRASH[0]) == ["SIGKILL"]


def _mutate(tmp_path, file, before, after):
    candidate = tmp_path / "mutant"
    shutil.copytree(TASK / "reference_a", candidate)
    path = candidate / file
    original = path.read_text()
    assert original.count(before) == 1, (file, before)
    path.write_text(original.replace(before, after))
    return candidate


def test_expiry_wait_survives_wall_clock_correction(monkeypatch):
    from slb.program_services import _v3_helpers as helpers

    class Clock:
        mono = 0.0
        wall = 100.0

        def monotonic(self):
            return self.mono

        def time(self):
            return self.wall

        def sleep(self, seconds):
            self.wall += seconds - (0.18 if self.mono == 0 else 0)
            self.mono += seconds

    clock = Clock()
    monkeypatch.setattr(helpers, "time", clock)
    start = helpers.ClockSample.now()
    start.wait_elapsed(0.73)
    assert clock.mono == pytest.approx(0.91)
    assert clock.wall == pytest.approx(100.73)
    with pytest.raises(RuntimeError, match="before-expiry"):
        start.require_open(0.85)
    clock.wall -= 4
    with pytest.raises(RuntimeError, match="wall clock jumped"):
        start.wait_elapsed(1.2)


@pytest.mark.parametrize(("ignored", "replacement"), [("tool", "tool"), ("ttl_seconds", "ttl")])
def test_matching_arguments_do_not_hide_a_different_proposal(tmp_path, ignored, replacement):
    original = 'if (row["tool"], row["arguments_json"], row["ttl_seconds"])'
    candidate = _mutate(tmp_path, "store.py", original, original.replace(f'row["{ignored}"]', replacement))
    _counterexample(_grade(candidate, "functional"), f"conflicting idempotency key reuse succeeded ({ignored})")


def test_rejected_conflict_cannot_extend_approval_deadline(tmp_path):
    # An upsert commits a deadline update before noticing the payload conflict.
    candidate = _mutate(
        tmp_path, "store.py", "raise IdempotencyConflict",
        '''conn.execute("UPDATE calls SET deadline = ? WHERE id = ?", (time.time() + ttl, row["id"]))
                    conn.commit()
                    raise IdempotencyConflict''',
    )
    _counterexample(_grade(candidate, "functional"), "approval after expiry: expected expired")


def test_replay_cannot_extend_fractional_ttl(tmp_path):
    candidate = _mutate(
        tmp_path, "store.py", "raise IdempotencyConflict",
        '''raise IdempotencyConflict
                conn.execute("UPDATE calls SET deadline = ? WHERE id = ?", (time.time() + ttl, row["id"]))''',
    )
    _counterexample(_grade(candidate, "functional"), "approval after expiry: expected expired")


@pytest.mark.parametrize(("profile", "label"), [
    ("functional", "live lost reply"),
    ("crash_recovery", "lost reply"),
])
def test_blind_replay_is_rejected_even_if_executor_deduplicates(tmp_path, profile, label):
    candidate = _mutate(tmp_path, "dispatcher.py",
                        "self._executor.lookup(call_id) if claim.attempt > 1 else None", "None")
    report = _grade(candidate, profile)
    _counterexample(report, f"{label}: resent execute for a committed call")
    if profile == "crash_recovery":
        assert _signals(report, CRASH[0]) == ["SIGKILL"]
    else:
        assert "interruptions" not in report["details"]


def test_approval_cannot_reopen_a_denied_call(tmp_path):
    candidate = _mutate(
        tmp_path, "store.py", 'if current["status"] != "pending":',
        '''if current["status"] != "pending" and not (
                current["status"] == "denied" and decision == "approved"
            ):''',
    )
    _counterexample(_grade(candidate, "functional"), "approval after denial: expected denied")


@pytest.mark.parametrize(("profile", "error"), [
    ("functional", "deny: expected a 2xx decision receipt"),
    ("concurrent", "decision race returned no successful receipt"),
])
def test_decisions_that_always_return_500_are_rejected(tmp_path, profile, error):
    candidate = _mutate(
        tmp_path, "main.py", '    @app.get("/health")',
        '''    @app.middleware("http")
    async def fail_decision_replies(request, call_next):
        from fastapi.responses import JSONResponse
        response = await call_next(request)
        if request.url.path.endswith(("/approve", "/deny")):
            return JSONResponse({}, status_code=500)
        return response

    @app.get("/health")''',
    )
    _counterexample(_grade(candidate, profile), error)


def test_reference_a_crash_recovery_in_official_docker():
    sandbox = SandboxConfig(mode="docker", image="slb-multilang:2027")
    if os.environ.get("SLB_REQUIRE_DOCKER_E2E") != "1":
        available, info = check_docker_available(sandbox)
        if not available:
            pytest.skip(f"Docker daemon unavailable: {info}")
        image = subprocess.run(
            [sandbox.docker_bin, "image", "inspect", sandbox.image], capture_output=True, timeout=5,
        )
        if image.returncode != 0:
            pytest.skip(f"Docker image unavailable: {sandbox.image}")

    report = grade_program_service_task(TASK, TASK / "reference_a", profile="crash_recovery", sandbox=sandbox)
    assert (report["verdict"], report["score"], report["termination_reason"]) == ("PASS", 1, "COMPLETED"), report
    assert report["official_eligible"] is True, report
    assert report["isolation_mode"] == "official_isolated_docker", report
    assert report["coverage"] == ["CRASH_RECOVERY(2/2)"], report
    assert _signals(report, CRASH[0]) == ["SIGKILL"]
    assert _signals(report, CRASH[1]) == ["SIGSTOP", "SIGCONT", "SIGKILL"]
