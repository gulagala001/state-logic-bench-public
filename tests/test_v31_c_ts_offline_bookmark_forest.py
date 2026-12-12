"""Independent Node replicas: causal relay, atomic conflict handling and recovery."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.sandbox import SandboxConfig, build_docker_client_env, check_docker_available
from slb.v2.track_c_program import ProgramServiceTaskBundle, export_program_service_task, grade_program_service_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_1/c31_ts_offline_bookmark_forest"
PROFILES = ("functional", "concurrent", "crash_recovery")
REFERENCES = ("reference_a", "reference_b")
CRASH = ("unresolved_history_survives_restart", "partitioned_trash_and_interrupted_import")


def test_export_is_a_runnable_but_incomplete_offline_library(tmp_path):
    task = ProgramServiceTaskBundle.load(TASK)
    assert task.required_profiles == PROFILES
    assert get_program_service(task.program_service_spec).crash_scenarios == CRASH
    dest = tmp_path / "export"
    export_program_service_task(TASK, dest)
    assert {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()} == {
        "intent.md", "task_public.json", "src/cli.ts", "src/protocol.ts", "src/library.ts"
    }
    for src in (TASK / "starter/src").glob("*.ts"):
        assert (dest / "src" / src.name).read_bytes() == src.read_bytes()
    _fails(dest, "functional", "phone cycle or orphan")


def _fails(candidate, profile, reason):
    result = grade_program_service_task(TASK, candidate, profile=profile)
    assert (result["verdict"], result["score"], result["termination_reason"]) == (
        "FAIL", 0, "COUNTEREXAMPLE_FOUND"
    ), result
    assert reason in result["error"], result


def _passes(candidate, profile, *, sandbox=None):
    result = grade_program_service_task(TASK, candidate, profile=profile, sandbox=sandbox)
    assert (result["verdict"], result["score"], result["termination_reason"]) == ("PASS", 1, "COMPLETED"), result
    assert result["official_eligible"] is (sandbox is not None)
    if profile == "crash_recovery":
        assert result["details"]["checkpoints"] == list(CRASH)
        signals = result["details"]["interruptions"]
        assert [[r["signal"] for r in signals[key]] for key in CRASH] == [
            ["SIGKILL"], ["SIGSTOP", "SIGCONT", "SIGKILL"]
        ]


@pytest.mark.parametrize("reference", REFERENCES)
@pytest.mark.parametrize("profile", PROFILES)
def test_independent_references(reference, profile):
    _passes(TASK / reference, profile)


def _mutant(tmp_path, reference, original, replacement):
    candidate = tmp_path / "candidate"
    shutil.copytree(TASK / reference, candidate)
    path = candidate / "src/library.ts"
    source = path.read_text()
    assert source.count(original) == 1
    path.write_text(source.replace(original, replacement))
    return candidate


def test_arrival_order_tie_break_is_locally_plausible_but_splits_devices(tmp_path):
    candidate = _mutant(tmp_path, "reference_a",
                        "ready.sort((a, b) => a.id === b.id ? 0 : a.id < b.id ? 1 : -1);", "")
    _passes(candidate, "functional")
    _fails(candidate, "concurrent", "peers diverged on conflicting moves or names")


def test_dropping_unresolved_edits_on_load_loses_the_only_relay_copy(tmp_path):
    candidate = _mutant(tmp_path, "reference_b", "new Map(saved.map(e => [e.id, e]))",
                        "new Map(saved.filter(e => e.after.every(id => saved.some(p => p.id === id)))"
                        ".map(e => [e.id, e]))")
    _passes(candidate, "functional")
    _fails(candidate, "crash_recovery", "relay lost, duplicated or changed accepted edits")


def test_conflict_must_not_commit_the_rest_of_the_packet(tmp_path):
    candidate = _mutant(tmp_path, "reference_a", "db.exec('ROLLBACK');\n              return false;",
                        "db.exec('COMMIT');\n              return false;")
    _fails(candidate, "functional", "rejected packet changed the tree")


@pytest.fixture(scope="module")
def docker():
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
    return sandbox


@pytest.mark.parametrize("reference", REFERENCES)
@pytest.mark.parametrize("profile", PROFILES)
def test_docker_grade(reference, profile, docker):
    _passes(TASK / reference, profile, sandbox=docker)
