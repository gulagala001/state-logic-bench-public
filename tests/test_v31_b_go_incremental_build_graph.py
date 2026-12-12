"""Black-box admission and counterexamples for incremental build previews."""

import os
import subprocess
from pathlib import Path

import pytest

from slb.sandbox import SandboxConfig, build_docker_client_env, check_docker_available
from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_1/b31_go_incremental_build_graph"
REFERENCES = ["reference.go", "reference_alt.go"]
SAFETY, USABILITY, RECOVERY, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


@pytest.fixture(scope="module", autouse=True)
def _go_cache():
    with pytest.MonkeyPatch.context() as patch:
        if not os.environ.get("GOCACHE"):
            patch.setenv("GOCACHE", subprocess.check_output(["go", "env", "GOCACHE"], text=True, timeout=10).strip())
        yield


def _assert_success(report):
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    assert report["counterexample"] is None and report["coverage"] == ["SAMPLED(24)"]
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    assert all(gate["passed"] and gate["checks_run"] > 0 for gate in gates.values())


@pytest.mark.parametrize("reference", REFERENCES)
def test_reference_builds_match_clean_rebuilds(reference):
    _assert_success(grade_design_kernel_task(TASK, TASK / reference, seed=20261212))


def test_export_has_no_tool_recipe_or_solution_leak(tmp_path):
    export_design_kernel_task(TASK, tmp_path)
    root = tmp_path / TASK.name
    assert {p.name for p in root.iterdir()} == {"go.mod", "contract.go", "task_public.json", "prompt.md", "solution.go"}
    assert (root / "solution.go").read_bytes() == (TASK / "solution_starter.go").read_bytes()
    assert 8 <= len((root / "prompt.md").read_text().splitlines()) <= 16
    report = grade_design_kernel_task(TASK, root)
    assert report["verdict"] == "FAIL" and report["counterexample"]["code"] == "rejected", report


@pytest.mark.parametrize("before,after,gate,scenario,code", [
    pytest.param(
        "text, present := read(path)\n\t\t\tif present != before.present || text != before.text",
        "text, _ := read(path)\n\t\t\tif text != before.text",
        SAFETY, "dynamic-redirect", "wrong_product", id="absent-is-not-empty",
    ),
    pytest.param(
        "range d.scans[unit] {", "range d.scans[unit][:0] {",
        USABILITY, "prune", "rescanned", id="unrelated-edit-rescans-entire-graph",
    ),
    pytest.param(
        "if d.requests[id] == nil {", "if d.requests[id] == nil || len(d.requests) > 1 {",
        USABILITY, "share", "lost_cancel", id="refuses-to-withdraw-shared-build",
    ),
    pytest.param(
        "d.update(key, err)", 'd.products[key] = output; d.update(key, err)',
        RECOVERY, "shared-tool-failure", "wrong_product", id="failed-compiler-poisons-next-build",
    ),
])
def test_real_regression_after_earlier_gates(tmp_path, before, after, gate, scenario, code):
    correct = (TASK / "reference.go").read_text()
    assert correct.count(before) == 1
    mutant = tmp_path / "solution.go"
    mutant.write_text(correct.replace(before, after))
    report = grade_design_kernel_task(TASK, mutant)
    assert (report["verdict"], report["termination_reason"], report["error_kind"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", "GATE_FAILED",
    ), report
    for earlier in GATES[:GATES.index(gate)]:
        assert report["stats"]["gates"][earlier]["passed"], report
    failure = report["counterexample"]
    assert (failure["gate"], failure["scenario"], failure["code"]) == (gate, scenario, code), report
    assert failure["trace"] and failure["last_view"]["Calls"]


@pytest.mark.parametrize("reference", REFERENCES)
def test_official_docker_grade(reference):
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
    report = grade_design_kernel_task(TASK, TASK / reference, sandbox=sandbox)
    _assert_success(report)
    assert report["official_eligible"] and report["isolation_mode"] == "official_isolated_docker"
