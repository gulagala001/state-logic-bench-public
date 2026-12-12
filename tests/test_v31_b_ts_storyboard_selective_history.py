"""Exercise the editor through the public bridge, never its private data structures."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from slb.design_kernels.process_bridge import ProcessSession
from slb.sandbox import SandboxConfig, build_docker_client_env, check_docker_available
from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_1/b31_ts_storyboard_selective_history"
JOURNAL = TASK / "reference_journal.ts"
FRONTIER = TASK / "reference_frontier.ts"
SAFETY, USABILITY, HEALING, FUZZ = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


def test_export_is_only_the_tablet_boundary(tmp_path):
    export_design_kernel_task(TASK, tmp_path)
    exported = tmp_path / TASK.name
    assert {p.name for p in exported.iterdir()} == {"task_public.json", "contract.ts", "prompt.md", "solution.ts"}
    assert (exported / "solution.ts").read_bytes() == (TASK / "solution_starter.ts").read_bytes()


def test_two_legitimate_winners(tmp_path):
    for filename in ("harness.ts", "contract.ts"):
        shutil.copy(TASK / filename, tmp_path)
    winners = set()
    for ref in (JOURNAL, FRONTIER):
        shutil.copy(ref, tmp_path / "solution.ts")
        with ProcessSession(["node", "harness.ts"], cwd=tmp_path) as tablet:
            events = []
            for user, parent in [("L", "one"), ("R", "two")]:
                tablet.call({"artist": user, "frames": ["one", "two", "card"]})
                result = tablet.call({"input": {"id": user, "local": {"drop": "card", "into": parent}}})
                events.append({"author": user, "id": user, "packet": result["packet"]})
            result = tablet.call({"input": events[0]})
            winners.add(result["scene"]["card"]["parent"])
    assert winners == {"one", "two"}


@pytest.mark.parametrize("ref", [JOURNAL, FRONTIER], ids=lambda p: p.stem)
def test_independent_designs_pass(ref):
    report = grade_design_kernel_task(TASK, ref, seed=17)
    assert report["verdict"] == "PASS", report
    assert report["coverage"] == ["SAMPLED(24)"]
    assert set(report["stats"]["gates"]) == {SAFETY, USABILITY, HEALING, FUZZ}


def _mutant(tmp_path, source, before, after):
    text = source.read_text()
    assert text.count(before) == 1
    target = tmp_path / "solution.ts"
    target.write_text(text.replace(before, after))
    report = grade_design_kernel_task(TASK, target)
    assert report["verdict"] == "FAIL" and report["termination_reason"] == "COUNTEREXAMPLE_FOUND", report
    return report["stats"]["gates"]


def test_discarding_own_echoes_passes_live_editing_but_loses_work_on_reopen(tmp_path):
    gates = _mutant(tmp_path, JOURNAL, "this.log.set(id, { ...(input.packet",
                    "if (input.author !== this.artist) this.log.set(id, { ...(input.packet")
    assert gates[SAFETY]["passed"] and gates[USABILITY]["passed"]
    failure = gates[HEALING]["counterexample"]
    assert failure["scenario"] == "reopen_backwards"
    assert failure["code"] == "wrong_drag_footprint", failure


def test_personal_palette_cannot_remove_another_artists_drag(tmp_path):
    gates = _mutant(tmp_path, FRONTIER, "if (target.owner === entry.owner) this.switch", "this.switch")
    failure = gates[SAFETY]["counterexample"]
    assert failure["scenario"] == "personal_palette"
    assert failure["code"] == "wrong_drag_footprint"


def test_undoing_an_earlier_grouping_must_not_rewrite_a_later_drag(tmp_path):
    # Replaying a selection against the revised hierarchy seems reasonable,
    # but a frame would jump just because its grouping was undone.
    gates = _mutant(tmp_path, JOURNAL, "for (const frame of members) {", """
        const selected = new Set(action.drag);
        for (const parent of selected) {
          for (const [id, item] of Object.entries(scene)) {
            if (item.parent === parent) selected.add(id);
          }
        }
        for (const frame of selected) {""")
    failure = gates[SAFETY]["counterexample"]
    assert failure["scenario"] == "selective_history"
    assert failure["code"] == "wrong_drag_footprint"


def test_three_way_cycle_not_just_direct_parent_check(tmp_path):
    gates = _mutant(tmp_path, JOURNAL, "if (ancestor === null)",
                    "if (action.into === null || scene[action.into].parent !== action.drop)")
    failure = gates[SAFETY]["counterexample"]
    assert failure["scenario"] == "mutual_nesting"
    assert failure["code"] == "impossible_layer_tree"


@pytest.mark.parametrize("ref", [JOURNAL, FRONTIER], ids=lambda p: p.stem)
def test_official_docker_grade(ref):
    sandbox = SandboxConfig(mode="docker", image="slb-multilang:2027")
    available, detail = check_docker_available(sandbox)
    if available:
        probe = subprocess.run([sandbox.docker_bin, "image", "inspect", "--format", "{{.Id}}", sandbox.image],
                               capture_output=True, text=True, timeout=10, env=build_docker_client_env())
        available, detail = probe.returncode == 0, probe.stderr
    if not available:
        if "SLB_REQUIRE_DOCKER_E2E" in os.environ:
            pytest.fail(detail)
        pytest.skip(detail)
    report = grade_design_kernel_task(TASK, ref, sandbox=sandbox)
    assert report["verdict"] == "PASS" and report["official_eligible"], report
    assert report["coverage"] == ["SAMPLED(24)"]
