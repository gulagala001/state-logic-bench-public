"""Verify canonical Track B task b21_player_seek_generation through production Track B grading."""

import json
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task

TASK_ID = "b21_player_seek_generation"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
SAFETY = "gate1_safety"
USABILITY = "gate2_usability"
HEALING = "gate3_self_healing"
FUZZ = "gate4_fuzz_interleaving"


@pytest.fixture
def bundle():
    return TASK


@pytest.mark.parametrize("name", ["reference_active_handle.py", "reference_scoped_sink.py"])
def test_independent_references_pass_production_grader(bundle, name):
    report = grade_design_kernel_task(bundle, bundle / "references" / name)
    assert (report["verdict"], report["score"], report["termination_reason"]) == ("PASS", 1, "COMPLETED"), report
    assert not report["official_eligible"]
    gates = report["stats"]["gates"]
    assert all(gate["passed"] and gate["checks_run"] > 0 for gate in gates.values()), gates
    assert gates[FUZZ]["checks_run"] == 24


@pytest.mark.parametrize("changes, gate, message, other_passes", [
    (
        (("event.handle == self.selected and not self.finished", "not self.finished"),),
        SAFETY,
        "stale or finished decode changed display or playback",
        (),
    ),
    (
        (("event.handle == self.selected and not self.finished", "(event.handle == self.selected or isinstance(event, End)) and not self.finished"),),
        SAFETY,
        "stale or duplicate end changed display or playback",
        (),
    ),
    (
        (("self.ports.playback_ended()", "pass  # deliberately suppress all viewer end signals"),),
        USABILITY,
        "real end of current decode did not reach viewer exactly once",
        (SAFETY,),
    ),
    (
        (("if isinstance(event, Seek):", "if isinstance(event, Seek):\n            if self.selected is not None and self.finished:\n                return"),),
        HEALING,
        "seek did not start exactly one decode at requested position",
        (SAFETY, USABILITY),
    ),
])
def test_faulty_designs_fail_at_intended_observable(bundle, tmp_path, changes, gate, message, other_passes):
    source = (bundle / "references" / "reference_active_handle.py").read_text(encoding="utf-8")
    for old, new in changes:
        assert source.count(old) == 1
        source = source.replace(old, new)
    mutant = tmp_path / "mutant.py"
    mutant.write_text(source, encoding="utf-8")
    report = grade_design_kernel_task(bundle, mutant)
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        "FAIL", 0, "COUNTEREXAMPLE_FOUND",
    ), report
    gates = report["stats"]["gates"]
    assert not gates[gate]["passed"]
    assert gates[gate]["failure"] == message
    assert gates[gate]["counterexample"]["trace"]
    assert all(gates[name]["passed"] for name in other_passes)


def test_export_only_reveals_world_ports_and_thin_brief(bundle, tmp_path):
    export = export_design_kernel_task(bundle, tmp_path / "export")
    public = Path(export["export_dir"])
    assert {item.name for item in public.iterdir()} == {
        "task_public.json", "prompt.md", "contract.py", "solution.py",
    }
    metadata = json.loads((public / "task_public.json").read_text(encoding="utf-8"))
    assert "design_kernel_spec" not in metadata
    prompt = (public / "prompt.md").read_text(encoding="utf-8").lower()
    assert not any(term in prompt for term in ("transition table", "reference_", "fuzz", "epoch", "mutex"))
