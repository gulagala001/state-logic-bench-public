"""Black-box qualification for the rotating log relay and two independent anti-shortcuts."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.sandbox import SandboxConfig, build_docker_client_env, check_docker_available
from slb.v2.track_c_program import (
    ProgramServiceTaskBundle,
    export_program_service_task,
    grade_program_service_task,
)

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_1/c31_go_rotating_log_relay"
CHECKS = {
    "functional": ["line_boundaries", "zero_wait_snapshot", "old_writer"],
    "concurrent": ["single_advance", "backpressure_and_wakeup"],
    "crash_recovery": ["unacknowledged_head", "offline_rotation", "paused_writers"],
}
REFERENCES = ("reference_a", "reference_b")


def test_export_only_exposes_public_starter(tmp_path):
    bundle = ProgramServiceTaskBundle.load(TASK)
    spec = get_program_service(bundle.program_service_spec)
    assert bundle.task_id == TASK.name
    assert bundle.required_profiles == tuple(CHECKS)
    assert spec.crash_scenarios == tuple(CHECKS["crash_recovery"])
    dest = tmp_path / "exported"
    export_program_service_task(TASK, dest)
    assert {f.name for f in dest.iterdir()} == {"go.mod", "main.go", "relay.go", "task_public.json", "intent.md"}
    for path in (TASK / "starter").iterdir():
        assert (dest / path.name).read_bytes() == path.read_bytes()
    assert (dest / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()


@pytest.fixture(scope="module")
def sandbox():
    config = SandboxConfig(mode="docker", image="slb-multilang:2027")
    available, why = check_docker_available(config)
    if available:
        result = subprocess.run([config.docker_bin, "image", "inspect", config.image],
                                capture_output=True, env=build_docker_client_env(), timeout=15)
        available, why = result.returncode == 0, result.stderr.decode()
    if not available:
        if os.environ.get("SLB_REQUIRE_DOCKER_E2E") == "1":
            pytest.fail(why)
        pytest.skip(why)
    return config


def _pass(candidate, profile, sandbox=None):
    report = grade_program_service_task(TASK, candidate, profile=profile, sandbox=sandbox)
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    assert report["details"]["checkpoints"] == CHECKS[profile]
    assert "cleanup_errors" not in report["details"]
    assert report["official_eligible"] is (sandbox is not None)
    if sandbox:
        assert report["isolation_mode"] == "official_isolated_docker"


@pytest.mark.parametrize("reference", REFERENCES)
@pytest.mark.parametrize("profile", CHECKS)
def test_reference(reference, profile):
    _pass(TASK / reference, profile)


@pytest.mark.parametrize("reference", REFERENCES)
@pytest.mark.parametrize("profile", CHECKS)
def test_reference_docker(reference, profile, sandbox):
    _pass(TASK / reference, profile, sandbox)


def _counterexample(candidate, profile, reason):
    report = grade_program_service_task(TASK, candidate, profile=profile)
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0), report
    assert reason in report["error"], report


def test_unfinished_line_is_not_a_delivery():
    _counterexample(TASK / "starter", "functional", "exposed a fragment")


def _mutant(tmp_path, before, after):
    candidate = tmp_path / "candidate"
    shutil.copytree(TASK / "reference_a", candidate)
    path = candidate / "relay.go"
    source = path.read_text()
    assert source.count(before) == 1
    path.write_text(source.replace(before, after))
    return candidate


def test_per_process_checkpoints_lose_the_head_only_after_restart(tmp_path):
    # Group durable state by a transient run identity instead of the stable consumer.
    candidate = _mutant(tmp_path, "return &Relay{input: input, data: data}", """
    run, err := os.MkdirTemp(data, "session-")
    if err != nil { panic(err) }
    return &Relay{input: input, data: run}""")
    _pass(candidate, "functional")
    _counterexample(candidate, "crash_recovery", "restart displaced the outstanding head")


def test_source_local_record_numbers_cannot_acknowledge_peer_lines(tmp_path):
    # An offset alone looks fine on the active file, but is not a delivery identity.
    candidate = _mutant(tmp_path, 'fmt.Sprintf("%s:%d:%d", source, inode, start)',
                        'fmt.Sprintf("%d", start)')
    _counterexample(candidate, "concurrent", "token reused for another record")


def test_reading_one_source_must_not_force_short_polling_elsewhere(tmp_path):
    candidate = _mutant(tmp_path, "end := time.Now().Add(wait)", "end := time.Now()")
    _pass(candidate, "functional")
    _counterexample(candidate, "concurrent", "empty long poll ended")


def test_tracking_only_one_archive_loses_the_unread_suffix(tmp_path):
    # One rotation is handled, even with a live old writer. During the outage,
    # however, the same file moves to .2 before two of its rows were delivered.
    candidate = _mutant(tmp_path, r"\.log(\.[0-9]+)?$", r"\.log(\.1)?$")
    _pass(candidate, "functional")
    report = grade_program_service_task(TASK, candidate, profile="crash_recovery")
    assert (report["verdict"], report["termination_reason"]) == ("FAIL", "COUNTEREXAMPLE_FOUND"), report
    assert report["details"]["checkpoints"] == ["unacknowledged_head"]
    assert "missing or malformed delivery (HTTP 204)" in report["error"], report


def test_zero_wait_does_not_mean_skip_existing_lines(tmp_path):
    candidate = _mutant(tmp_path, "end := time.Now().Add(wait)", """
    if wait == 0 { return nil, nil }
    end := time.Now().Add(wait)""")
    report = grade_program_service_task(TASK, candidate, profile="functional")
    assert report["verifier_revision"] == 2
    assert report["verdict"] == "FAIL" and report["error_kind"] == "BEHAVIOR_FAILED", report
    assert report["details"]["checkpoints"] == ["line_boundaries"]
    assert "missing or malformed delivery (HTTP 204)" in report["error"]
