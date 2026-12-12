"""Offline qualification of the multiprocess lease desk, through its public grader."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from slb.sandbox import SandboxConfig, build_docker_client_env, check_docker_available
from slb.v2.track_b_kernel import grade_design_kernel_task

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v3_0/b30_go_multiproc_lease_work_coordinator"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)
PUBLIC = {
    "task_format": "v2_design_kernel", "track": "B", "task_id": TASK.name, "language": "go",
    "origin_date": "2026-12-09", "family": "multiproc_lease_work_coordinator", "tier": 3,
    "quadrant": "business_collab_server", "max_wall_seconds": 60.0,
    "files": {"prompt": "prompt.md", "contract": "contract.go", "solution": "solution.go"},
}


@pytest.fixture(scope="module", autouse=True)
def _share_go_build_cache():
    # Each grade gets a fresh HOME. Reuse Go's content-addressed build cache,
    # respecting an explicit cache supplied by CI and restoring the environment.
    with pytest.MonkeyPatch.context() as patch:
        if not os.environ.get("GOCACHE"):
            cache = subprocess.run(
                ["go", "env", "GOCACHE"], check=True, capture_output=True, text=True, timeout=10,
            ).stdout.strip()
            patch.setenv("GOCACHE", cache)
        yield


def _cli(*args):
    result = subprocess.run(
        [sys.executable, "-m", "slb.cli", *map(str, args)], cwd=ROOT,
        capture_output=True, text=True, timeout=105,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def _assert_first_failure(report, gate, scenario, code):
    # A compile error, deadline, or broken harness is not a killed mutant.
    assert (report["verdict"], report["termination_reason"], report["error_kind"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", "GATE_FAILED", 0,
    ), report
    assert report["task_id"] == TASK.name
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for earlier in GATES[:GATES.index(gate)]:
        assert gates[earlier]["passed"] is True and gates[earlier]["checks_run"] > 0, report
    result = gates[gate]
    assert result["passed"] is False and result["checks_run"] > 0, report
    assert result["failure"] and result["failure"] == report["error_message"], report
    witness = result["counterexample"]
    assert witness and report["counterexample"] == {**witness, "gate": gate}, report
    assert (witness["scenario"], witness["code"]) == (scenario, code), report
    assert witness["trace"] and witness["last_view"], report


@pytest.mark.parametrize("reference", ["reference.go", "reference_alt.go"])
def test_independent_references_pass_all_gates(reference):
    report = grade_design_kernel_task(TASK, TASK / reference)
    assert report["verifier_revision"] == 3
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    assert report["task_id"] == TASK.name and report["track"] == "B"
    assert report["isolation_mode"] == "trusted_local_subprocess" and report["official_eligible"] is False
    assert report["error_kind"] is None and report["counterexample"] is None, report
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for result in gates.values():
        assert result["passed"] is True and result["checks_run"] > 0, report
        assert result["failure"] is None and result["counterexample"] is None, report
    samples = gates[FUZZ]["checks_run"]
    assert samples >= 8 and report["coverage"] == [f"SAMPLED({samples})"], report


def test_unplanned_heartbeat_silence_does_not_fail_a_correct_watchdog(tmp_path):
    # Preserve the process and its pending frame, but delay its next beat
    # beyond SilenceLimit without the driver's normal kill/hang command.
    task = shutil.copytree(TASK, tmp_path / TASK.name)
    harness = task / "harness_main.go"
    source = harness.read_text(encoding="utf-8")
    ticker = "ticker := time.NewTicker(20 * time.Millisecond)"
    assert source.count(ticker) == 1
    harness.write_text(source.replace(ticker, """
        period := 20 * time.Millisecond
        if launch.Job == "slow-desk" { period = time.Second }
        ticker := time.NewTicker(period)
    """), encoding="utf-8")
    report = grade_design_kernel_task(task, task / "reference.go")
    assert (report["verdict"], report["termination_reason"], report["official_eligible"]) == (
        "INCONCLUSIVE", "INFRA_ERROR", False,
    ), report
    assert "Unexpected worker silence before replacement: slow-desk attempt 1" in report["error_message"]
    assert "limit 180 ms" in report["error_message"]
    assert report["counterexample"] is None


def test_cli_exports_only_the_public_port_and_starter_fails_cleanly(tmp_path):
    root = tmp_path / "export"
    dest = root / TASK.name
    exported = _cli("export", "--task", TASK, "--track", "B", "--out", root)
    assert exported == {**PUBLIC, "export_dir": str(dest.resolve())}
    copies = {"prompt.md": "prompt.md", "contract.go": "contract.go", "go.mod": "go.mod",
              "solution.go": "solution_starter.go"}
    assert {p.relative_to(root).as_posix() for p in root.rglob("*")} == {
        TASK.name, *(f"{TASK.name}/{name}" for name in (*copies, "task_public.json")),
    }
    assert dest.is_dir() and not dest.is_symlink()
    for path in dest.iterdir():
        assert path.is_file() and not path.is_symlink(), path
    for name, source in copies.items():
        assert (dest / name).read_bytes() == (TASK / source).read_bytes()
    assert json.loads((dest / "task_public.json").read_text(encoding="utf-8")) == PUBLIC
    lines = (dest / "prompt.md").read_text(encoding="utf-8").splitlines()
    assert 10 <= len(lines) <= 14 and all(line.strip() for line in lines)

    # The exported directory is directly usable by the public Track B grader.
    report = grade_design_kernel_task(TASK, dest)
    _assert_first_failure(report, SAFETY, "duplicate", "progress")


# Each candidate keeps the rest of the actor reference intact. The assertions
# identify the *external* regression, not just any failing gate or RPC error.
@pytest.mark.parametrize("before,after,gate,scenario,code", [
    pytest.param(
        '!active && a.settled[c.job] == ""', '!active && len(a.running) == 0 && a.settled[c.job] == ""',
        USABILITY, "independent-incidents", "progress", id="one-job-at-a-time",
    ),
    pytest.param(
        "a.launch(job, attempt.epoch+1)", "delete(a.running, job); a.settled[job] = Canceled",
        HEALING, "kill", "progress", id="worker-exit-is-terminal",
    ),
    pytest.param(
        "w.SetFence(c.job, 0)", "// Stop the worker without revoking its in-flight output.",
        SAFETY, "withdraw", "revoked_write", id="cancel-without-fence",
    ),
    pytest.param(
        "a.launch(job, attempt.epoch+1)", "a.launch(job, attempt.epoch)",
        HEALING, "kill", "stale_authority", id="replacement-reuses-epoch",
    ),
    pytest.param(
        "a.running[job] = actorAttempt{epoch: epoch, worker: a.w.Start(job, epoch)}",
        "worker := a.w.Start(job, epoch); time.AfterFunc(800*time.Millisecond, worker.Stop); "
        "a.running[job] = actorAttempt{epoch: epoch, worker: worker}",
        HEALING, "repeated-faults", "starved_healthy", id="fixed-worker-age-limit",
    ),
    pytest.param(
        "a.launch(job, attempt.epoch+1)",
        "if attempt.epoch == 2 { delete(a.running, job); a.settled[job] = Canceled } "
        "else { a.launch(job, attempt.epoch+1) }",
        HEALING, "repeated-faults", "progress", id="second-fault-is-terminal",
    ),
    pytest.param(
        "case actorCancel:\n\t\t\t\tif attempt, active := a.running[c.job]; active {",
        "case actorCancel:\n\t\t\t\tif attempt, active := a.running[c.job]; active && attempt.epoch == 1 {",
        HEALING, "withdraw-replacement", "lost_cancel", id="cannot-withdraw-replacement",
    ),
    pytest.param(
        "a.settle(job, attempt)", "if a.w.Committed(job) != 0 { a.settle(job, attempt) }",
        SAFETY, "shutdown", "orphan", id="close-leaves-uncommitted-worker-alive",
    ),
    pytest.param(
        "a.settle(job, attempt)", "a.settle(job, attempt); break",
        USABILITY, "parallel-shutdown", "orphan", id="close-stops-only-one-worker",
    ),
    pytest.param(
        "a.settle(job, attempt)", "if attempt.epoch == 1 { a.settle(job, attempt) }",
        HEALING, "shutdown-replacement", "orphan", id="close-skips-replacement-worker",
    ),
])
def test_targeted_regression_has_expected_first_failure(tmp_path, before, after, gate, scenario, code):
    source = (TASK / "reference.go").read_text(encoding="utf-8")
    assert source.count(before) == 1, f"mutation anchor drifted: {before}"
    candidate = tmp_path / "solution.go"
    candidate.write_text(source.replace(before, after, 1), encoding="utf-8")
    _assert_first_failure(grade_design_kernel_task(TASK, candidate), gate, scenario, code)


def test_slow_recovery_and_non_worker_fence_writes_are_allowed(tmp_path):
    source = (TASK / "reference_alt.go").read_text(encoding="utf-8")
    # These register values are never used as worker leases. Move between
    # them and take longer than the old per-poll ceiling to recover.
    for before, after in (
        ("j.w.SetFence(j.id, j.epoch)",
         "j.w.SetFence(j.id, 1<<63); j.w.SetFence(j.id, (1<<63)-1); j.w.SetFence(j.id, j.epoch)"),
        ("case retry:\n\t\tj.launchLocked()",
         "case retry:\n\t\ttime.Sleep(1750 * time.Millisecond)\n\t\tj.launchLocked()"),
    ):
        assert source.count(before) == 1, f"mutation anchor drifted: {before}"
        source = source.replace(before, after, 1)
    candidate = tmp_path / "solution.go"
    candidate.write_text(source, encoding="utf-8")
    report = grade_design_kernel_task(TASK, candidate)
    assert report["verdict"] == "PASS", report


def test_official_docker_grade():
    sandbox = SandboxConfig(mode="docker", image="slb-multilang:2027")
    available, detail = check_docker_available(sandbox)
    if available:
        probe = subprocess.run(
            [sandbox.docker_bin, "image", "inspect", "--format", "{{.Id}}", sandbox.image],
            capture_output=True, text=True, timeout=10, env=build_docker_client_env(),
        )
        available, detail = probe.returncode == 0, probe.stderr
    if not available:
        if "SLB_REQUIRE_DOCKER_E2E" in os.environ:
            pytest.fail(f"required Docker/image unavailable: {detail}")
        pytest.skip(f"Docker/image unavailable: {detail}")

    report = grade_design_kernel_task(TASK, TASK / "reference.go", sandbox=sandbox)
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    assert report["isolation_mode"] == "official_isolated_docker", report
    assert report["official_eligible"] is True and report["policy_overridden"] is False, report
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES), report
    for result in gates.values():
        assert result["passed"] is True and result["checks_run"] > 0, report
