"""Calendar contract, dual-design acceptance, and independently runnable near misses."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from slb.sandbox import SandboxConfig, build_docker_client_env, check_docker_available
from slb.v2.track_c_program import export_program_service_task, grade_program_service_task

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_1/c31_rs_recurring_calendar"
COVERAGE = {
    "functional": "SAMPLED(3)",
    "concurrent": "CONCURRENT_SAMPLED(3,max_in_flight=8)",
    "crash_recovery": "CRASH_RECOVERY(3/3)",
}


def test_public_calendar_is_the_offline_prototype(tmp_path):
    out = tmp_path / "handout"
    meta = export_program_service_task(TASK, out)
    assert meta == json.loads((out / "task_public.json").read_text())
    assert meta["task_id"] == TASK.name and meta["language"] == "rust"
    assert {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()} == {
        "intent.md", "task_public.json", "Cargo.lock", "Cargo.toml", "src/main.rs", "src/wire.rs", "src/date.rs",
    }
    for ref in ("reference_a", "reference_b"):
        for name in ("src/wire.rs", "src/date.rs", "Cargo.toml", "Cargo.lock"):
            assert (out / name).read_bytes() == (TASK / ref / name).read_bytes()
    _reject(out, "functional", "wrong instances at revision 5", ["calendar_identity_and_count"])


def _accept(candidate, profile, sandbox=None):
    report = grade_program_service_task(TASK, candidate, profile=profile, sandbox=sandbox)
    assert report["official_eligible"] is (sandbox is not None), report
    assert (report["verdict"], report["termination_reason"]) == ("PASS", "COMPLETED"), report
    assert report["coverage"] == [COVERAGE[profile]]
    assert len(report["details"]["checkpoints"]) == 3
    assert "cleanup_errors" not in report["details"]
    if profile == "crash_recovery":
        assert report["details"]["sigkills"] == 4


def _reject(candidate, profile, message, completed):
    report = grade_program_service_task(TASK, candidate, profile=profile)
    assert (report["verdict"], report["termination_reason"]) == ("FAIL", "COUNTEREXAMPLE_FOUND"), report
    assert message in report["error"], report
    assert report["details"]["checkpoints"] == completed


@pytest.mark.parametrize("ref", ["reference_a", "reference_b"])
@pytest.mark.parametrize("profile", COVERAGE)
def test_reference_offline(tmp_path, monkeypatch, ref, profile):
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "empty-cargo-home"))
    _accept(TASK / ref, profile)


def _mutate(tmp_path, old, new):
    candidate = shutil.copytree(TASK / "reference_a", tmp_path / "candidate")
    path = candidate / "src/main.rs"
    source = path.read_text()
    assert source.count(old) == 1
    path.write_text(source.replace(old, new))
    return candidate


def test_blanket_revision_check_loses_valid_offline_work(tmp_path):
    # Safe-looking series-wide CAS rejects all but one of eight independent edits.
    candidate = _mutate(tmp_path, "base == 0 || base > self.revision", "base != self.revision")
    _accept(candidate, "functional")
    _reject(candidate, "concurrent", "lost a disjoint offline edit", [])


def test_persisting_values_without_conflict_history_allows_stale_overwrite(tmp_path):
    # Restored views are perfect, but an old device can now overwrite a moved exception.
    candidate = _mutate(tmp_path, "s.original, s.plan.0, s.plan.1, s.last_edit",
                        "s.original, s.plan.0, s.plan.1, 1")
    _accept(candidate, "functional")
    _reject(candidate, "crash_recovery", "ONE: accepted an invalid or overlapping change", ["exception_overlay"])


def test_replacing_plan_must_not_resurrect_cancelled_instance(tmp_path):
    candidate = _mutate(tmp_path, "Change::Future(day, title) => {",
                        "Change::Future(day, title) => { s.exception = None;")
    _reject(candidate, "functional", "wrong instances at revision 5", ["calendar_identity_and_count"])


@pytest.fixture(scope="module")
def calendar_sandbox():
    config = SandboxConfig(mode="docker")
    available, why = check_docker_available(config)
    if available:
        image = subprocess.run(
            [config.docker_bin, "image", "inspect", "--format", "{{.Id}}", config.image],
            capture_output=True, env=build_docker_client_env(), timeout=15, text=True,
        )
        available, why = image.returncode == 0, image.stderr
    if not available:
        if os.environ.get("SLB_REQUIRE_DOCKER_E2E") == "1":
            pytest.fail(why)
        pytest.skip(why)
    return config


@pytest.mark.parametrize("ref", ["reference_a", "reference_b"])
@pytest.mark.parametrize("profile", COVERAGE)
def test_reference_docker(ref, profile, calendar_sandbox):
    _accept(TASK / ref, profile, calendar_sandbox)


def test_bad_build_is_not_a_calendar_counterexample(tmp_path):
    candidate = tmp_path / "broken"
    shutil.copytree(TASK / "starter", candidate)
    (candidate / "src/main.rs").write_text("fn main( {")
    report = grade_program_service_task(TASK, candidate, profile="functional")
    assert report["verdict"] == "FAIL" and report["error_kind"] == "BUILD_FAILED", report
    assert report["details"]["checkpoints"] == []
