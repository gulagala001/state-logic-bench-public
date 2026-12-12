"""Export and grade the notebook through the same subprocess used for submissions."""

import ast
import json
import re
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


ID = "b21_collab_doc_sync_engine"
TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1" / ID
HUB = TASK / "references/reference_hub_sequencer.py"
PEER = TASK / "references/reference_lww_crdt.py"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


def grade(candidate, verdict, seed=20261124):
    report = grade_design_kernel_task(TASK, candidate, seed=seed)
    assert report["verdict"] == verdict, report
    assert report["official_eligible"] is False
    assert report["termination_reason"] == ("COMPLETED" if verdict == "PASS" else "COUNTEREXAMPLE_FOUND")
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for g in gates.values():
        assert set(g) == {"passed", "checks_run", "failure", "counterexample"}
        assert g["checks_run"] > 0
        if g["passed"]:
            assert g["failure"] is g["counterexample"] is None
        else:
            assert g["failure"] and g["counterexample"]["trace"] and g["counterexample"]["scenario"]
    assert report["stats"]["seed"] == seed
    assert report["coverage"] == [f"SAMPLED({gates[FUZZ]['checks_run']})"]
    return gates


@pytest.mark.parametrize("candidate", [HUB, PEER], ids=lambda p: p.stem)
def test_two_architectures_pass_all_four_gates(candidate):
    gates = grade(candidate, "PASS")
    assert all(g["passed"] for g in gates.values())
    assert gates[FUZZ]["checks_run"] == 20


def test_export_contains_only_public_material(tmp_path):
    export = export_design_kernel_task(TASK, tmp_path)
    dest = Path(export["export_dir"])
    files = {"solution": "solution.py", "prompt": "prompt.md", "contract": "contract.py"}
    assert {p.name for p in dest.iterdir()} == {"task_public.json", *files.values()}
    public = json.loads((dest / "task_public.json").read_text())
    assert public == {
        "task_format": "v2_design_kernel", "track": "B", "task_id": ID, "tier": 3,
        "origin_date": "2026-11-25", "family": "collab_doc_sync_engine", "quadrant": "client_interaction",
        "max_wall_seconds": 60.0, "files": files,
    }
    for name in files.values():
        source = "solution_starter.py" if name == "solution.py" else name
        assert (dest / name).read_bytes() == (TASK / source).read_bytes()


def test_prompt_is_an_open_design_brief():
    prompt = (TASK / "prompt.md").read_text().lower()
    assert len(prompt.splitlines()) <= 30
    assert not re.search(r"^\s*\|.*\||```|transition (?:table|matrix)|gate[1-4]|"
                         r"\b(?:crdt|lww|lamport|ot|wal|seeds?)\b|reference_|vector clock|"
                         r"sequencer|snapshot|tombstone|\d+ (?:seconds|ticks)", prompt, re.M)
    for concern in ("offline", "undo", "redo", "same section", "reconnect"):
        assert concern in prompt


def test_contract_prescribes_only_world_io():
    tree = ast.parse((TASK / "contract.py").read_text())
    classes = {c.name: c for c in tree.body if isinstance(c, ast.ClassDef)}
    expected = {"WorldBackend": {"now", "publish_client_view", "send_packet"},
                "CollabSyncSystem": {"on_user_action", "on_connectivity_change", "on_network_packet", "on_clock_tick"}}
    for name, methods in expected.items():
        cls = classes.pop(name)
        assert {fn.name for fn in cls.body if isinstance(fn, ast.FunctionDef)} == methods
    assert set(classes) == {"UserEdit", "UserUndo", "UserRedo", "ClientConnectivity", "NetworkPacket"}
    for record in classes.values():
        assert [ast.unparse(d) for d in record.decorator_list] == ["dataclass(frozen=True)"]


# Faults are complete candidate variants, never patches to the world or oracle.
# Use short, checked source substitutions to isolate one real protocol mistake.
_OVERWRITE = (HUB, 'if kind == "write":', 'if kind == "write":\n        pages.clear()')
_READONLY = (HUB, 'if action.op_id in self.seen:', 'if not self.online or action.op_id in self.seen:')
_GLOBAL_UNDO = (HUB, 'elif kind == "back" and done:', '''elif kind == "back" and done:
        # Mistake: rewind the globally most recent action, whoever authored it.
        done = max((s for s in book["done"].values() if s), key=lambda s: s[-1][1])''')
_LOCAL_WINS = (PEER, 'or winners[section][0] < stamp:',
               'or (stamp[1] == self.me, stamp) > (winners[section][0][1] == self.me, winners[section][0]):')
_DUPLICATE_COMMIT = (HUB, 'if command[0] == self.book["through"].get(author, 0) + 1:',
                     'if command[0] >= self.book["through"].get(author, 0):')
_NO_RETRY = (PEER, 'if self.me != "hub" and now_s - self.last_send >= 2.0:',
             'if False:  # send on edit and reconnect, never retry lost exchanges')
_STALE_REDO = (HUB, '        undone.clear()', '        # abandoned branch incorrectly retained')
_OLD_SNAPSHOT = (HUB, 'if snapshot["revision"] > self.book["revision"]:', 'if True:  # install even old receipts')


def variant(tmp_path, fault):
    reference, before, after = fault
    source = reference.read_text()
    assert source.count(before) == 1
    path = tmp_path / "solution.py"
    path.write_text(source.replace(before, after))
    return path


@pytest.mark.parametrize(("fault", "gate", "scenario", "reason"), [
    pytest.param(_OVERWRITE, SAFETY, "disjoint", "disjoint edits", id="full-doc-overwrite"),
    pytest.param(_READONLY, USABILITY, "local-on-the-train", "not immediately visible", id="offline-readonly"),
    pytest.param(_GLOBAL_UNDO, SAFETY, "author-undo", "undo damaged unrelated work", id="global-undo"),
    pytest.param(_LOCAL_WINS, SAFETY, "conflicting", "did not converge", id="prefer-own-conflict"),
    pytest.param(_DUPLICATE_COMMIT, SAFETY, "duplicate-packets", "phantom edit", id="duplicate-commit"),
    pytest.param(_NO_RETRY, HEALING, "lost-reconnect", "failed to heal", id="one-shot-reconnect"),
    pytest.param(_STALE_REDO, USABILITY, "branching-history", "did not invalidate redo", id="stale-redo"),
    pytest.param(_OLD_SNAPSHOT, SAFETY, "replayed-actions-and-traffic", "stale replay", id="stale-receipt"),
])
def test_broken_design_fails_for_the_intended_reason(tmp_path, fault, gate, scenario, reason):
    result = grade(variant(tmp_path, fault), "FAIL")[gate]
    assert not result["passed"]
    assert result["counterexample"]["scenario"] == scenario, result
    assert reason in result["failure"], result


def test_fuzz_replays_with_the_same_seed(tmp_path):
    candidate = variant(tmp_path, _READONLY)
    first, again, other = (grade(candidate, "FAIL", seed)[FUZZ] for seed in (101, 101, 204))
    assert not first["passed"] and "offline" in first["failure"]
    assert first == again
    assert first["counterexample"]["case_seed"] != other["counterexample"]["case_seed"]
    assert first["counterexample"]["trace"] != other["counterexample"]["trace"]
