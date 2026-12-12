"""End-to-end calibration through the public Rust kernel grader."""

import os
import subprocess
from pathlib import Path

import pytest

from slb.sandbox import SandboxConfig, build_docker_client_env, check_docker_available
from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_1/b31_rs_playback_queue"
WINDOW = TASK / "references/reference_window.rs"
POOL = TASK / "references/reference_pool.rs"
SAFETY = "gate1_safety"
USABILITY = "gate2_usability"
HEALING = "gate3_self_healing"
FUZZ = "gate4_fuzz_interleaving"


def test_public_surface_and_no_service(tmp_path):
    dest = Path(export_design_kernel_task(TASK, tmp_path)["export_dir"])
    assert {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()} == {
        "Cargo.toml", "prompt.md", "src/contract.rs", "src/lib.rs", "task_public.json",
    }
    result = grade_design_kernel_task(TASK, dest)
    assert result["verdict"] == "FAIL", result
    assert result["counterexample"]["code"] == "selected song was not prepared"


@pytest.mark.parametrize("reference", [WINDOW, POOL], ids=["window", "pool"])
def test_distinct_schedulers(reference, tmp_path):
    dest = Path(export_design_kernel_task(TASK, tmp_path)["export_dir"])
    (dest / "src/lib.rs").write_bytes(reference.read_bytes())
    result = grade_design_kernel_task(TASK, dest, seed=411291)
    assert result["verdict"] == "PASS", result
    assert result["coverage"] == ["SAMPLED(24)"]
    assert all(gate["passed"] for gate in result["stats"]["gates"].values())


@pytest.mark.parametrize(("before", "after", "gate", "scenario", "reason"), [
    pytest.param(
        "if slot.deck == d {", "if slot.deck == d || !self.started {",
        SAFETY, "jump-and-late-callbacks", "restarted or played unready deck", id="stale-load",
    ),
    pytest.param(
        "self.started && self.hold != value", "self.started && self.hold != value && value",
        USABILITY, "pause-and-buffer", "device pause disagrees with listener", id="mute-on-resume",
    ),
    pytest.param(
        "now - self.since >= self.patience", "now - self.since > self.patience",
        HEALING, "silent-preload", "spent or abandoned decoder not released", id="silent-deadline",
    ),
    pytest.param(
        "self.bad.remove(&id);", "self.bad.clear();",
        HEALING, "failed-occurrences", "prepared abandoned or wrong song", id="resurrect-broken-song",
    ),
])
def test_partial_player_loses_real_service(tmp_path, before, after, gate, scenario, reason):
    source = WINDOW.read_text()
    assert source.count(before) == 1
    candidate = tmp_path / "lib.rs"
    candidate.write_text(source.replace(before, after))
    report = grade_design_kernel_task(TASK, candidate)
    assert report["verdict"] == "FAIL" and report["error_kind"] == "GATE_FAILED", report
    gates = report["stats"]["gates"]
    witness = gates[gate]["counterexample"]
    assert witness and witness["scenario"] == scenario and witness["code"] == reason, witness
    if gate == HEALING:
        assert gates[SAFETY]["passed"] and gates[USABILITY]["passed"], report


@pytest.mark.parametrize("reference", [WINDOW, POOL], ids=["window", "pool"])
def test_docker_reference(reference):
    config = SandboxConfig(mode="docker", image="slb-multilang:2027")
    ready, detail = check_docker_available(config)
    if ready:
        probe = subprocess.run(
            [config.docker_bin, "image", "inspect", "--format", "{{.Id}}", config.image],
            env=build_docker_client_env(), capture_output=True, text=True, timeout=10,
        )
        ready, detail = probe.returncode == 0, probe.stderr
    if not ready:
        if "SLB_REQUIRE_DOCKER_E2E" in os.environ:
            pytest.fail(detail)
        pytest.skip(detail)
    report = grade_design_kernel_task(TASK, reference, sandbox=config)
    assert report["verdict"] == "PASS" and report["official_eligible"], report
    assert report["stats"]["gates"][FUZZ]["checks_run"] == 24
