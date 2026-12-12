"""Black-box tests run the same contestant adapter for valid designs and mutants."""

import os
from pathlib import Path
import subprocess

import pytest

from slb.sandbox import SandboxConfig, build_docker_client_env, check_docker_available
from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_1/b31_py_agent_handoff_inbox"
SAFETY = "gate1_safety"
USABILITY = "gate2_usability"
HEALING = "gate3_self_healing"
FUZZ = "gate4_fuzz_interleaving"


def test_export_preserves_design_freedom(tmp_path):
    export_design_kernel_task(TASK, tmp_path)
    files = tmp_path / TASK.name
    assert {p.name for p in files.iterdir()} == {"prompt.md", "contract.py", "solution.py", "task_public.json"}
    assert (files / "solution.py").read_bytes() == (TASK / "solution_starter.py").read_bytes()
    assert len((files / "prompt.md").read_text().splitlines()) <= 13


def _passed(report):
    assert (report["verdict"], report["score"]) == ("PASS", 1), report
    gates = report["stats"]["gates"]
    assert all(g["passed"] and g["checks_run"] for g in gates.values())
    assert gates[FUZZ]["checks_run"] == 24
    assert report["coverage"] == ["SAMPLED(24)"]


@pytest.mark.parametrize("reference,seed", [("reference_a.py", 20261212), ("reference_b.py", 137)])
def test_both_live_and_projected_inboxes(reference, seed):
    report = grade_design_kernel_task(TASK, TASK / reference, seed=seed)
    _passed(report)
    assert not report["official_eligible"]


@pytest.mark.parametrize("original,old,new,gate,scenario,reason", [
    pytest.param("a", "self._assign(notice.key, notice.caller)",
                 "self._assign(notice.key, self.parent[notice.worker])",
                 SAFETY, "followup", "expected lead to review", id="routes-to-spawn-parent"),
    pytest.param("b", 'elif not notice.online:', 'elif False:',
                 HEALING, "lost_reviewer", "offline cards", id="orphaned-review"),
    pytest.param("a", "if notice.key not in self.replies:",
                 "if notice.key in self.owners and notice.key not in self.replies:",
                 HEALING, "compaction", "missing, premature or wrong reply", id="loses-early-reply"),
    pytest.param("b", "return json.dumps(self.log)",
                 'return json.dumps([e for e in self.log if e[0] != "adopt"])',
                 HEALING, "compaction", "expected lead to review", id="loses-takeover-on-restart"),
    pytest.param("a", "if value == button:",
                 "if value == button and (key in self.replies or self.owners[key] == viewer):",
                 USABILITY, "independent", "live button rejected", id="defers-takeover-until-delivery"),
    pytest.param("b", "elif lead == viewer:", "elif lead == viewer and text is not None:",
                 SAFETY, "followup", "lead cannot take over", id="no-control-before-reply"),
    pytest.param("a", "if any(self.owners[key] is not None for key in keys):",
                 "if any(key not in self.replies for key in keys):",
                 SAFETY, "followup", "premature", id="mistakes-delivery-for-review"),
    pytest.param("a", "if value == button:", "if value == button or not button.isdecimal():",
                 SAFETY, "race", "invalid click", id="unknown-command"),
])
def test_live_faults(tmp_path, original, old, new, gate, scenario, reason):
    source = (TASK / f"reference_{original}.py").read_text()
    assert source.count(old) == 1
    mutant = tmp_path / "solution.py"
    mutant.write_text(source.replace(old, new))
    result = grade_design_kernel_task(TASK, mutant)
    assert (result["verdict"], result["error_kind"]) == ("FAIL", "GATE_FAILED"), result
    if gate == USABILITY:
        assert result["stats"]["gates"][SAFETY]["passed"], result
    if gate == HEALING:
        assert all(result["stats"]["gates"][g]["passed"] for g in (SAFETY, USABILITY)), result
    assert result["counterexample"]["gate"] == gate, result
    assert result["counterexample"]["scenario"] == scenario, result
    assert reason in result["error_message"], result


def test_starter_is_nonfunctional():
    result = grade_design_kernel_task(TASK, TASK / "solution_starter.py")
    assert result["verdict"] == "FAIL"
    assert not result["stats"]["gates"][USABILITY]["passed"]


@pytest.mark.parametrize("reference", ["reference_a.py", "reference_b.py"])
def test_docker_inbox(reference):
    sandbox = SandboxConfig(mode="docker", image="slb-multilang:2027")
    available, detail = check_docker_available(sandbox)
    if available:
        probe = subprocess.run([sandbox.docker_bin, "image", "inspect", "--format", "{{.Id}}", sandbox.image],
                               capture_output=True, text=True, timeout=10, env=build_docker_client_env())
        available, detail = probe.returncode == 0, probe.stderr
    if not available:
        if "SLB_REQUIRE_DOCKER_E2E" in os.environ:
            pytest.fail(f"required Docker/image unavailable: {detail}")
        pytest.skip(f"Docker/image unavailable: {detail}")
    report = grade_design_kernel_task(TASK, TASK / reference, sandbox=sandbox)
    _passed(report)
    assert report["official_eligible"]
