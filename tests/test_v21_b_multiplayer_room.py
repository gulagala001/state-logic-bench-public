"""Grade complete submissions through the physical I/O in the real Track B runner."""

import ast
import json
import re
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


TASK_ID = "b21_multiplayer_room_authority"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
EVENT_FSM = TASK / "references" / "reference_event_fsm.py"
RECONCILER = TASK / "references" / "reference_reconciler.py"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


def _results(report, failed):
    verdict = ("FAIL", 0, "COUNTEREXAMPLE_FOUND") if failed else ("PASS", 1, "COMPLETED")
    assert (report["verdict"], report["score"], report["termination_reason"]) == verdict, report
    assert report["official_eligible"] is False
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for gate, result in gates.items():
        assert result["checks_run"] > 0
        if gate in failed:
            assert result["passed"] is False, (gate, result)
            assert result["failure"], result
            assert result["counterexample"]["scenario"] and result["counterexample"]["trace"], result
        else:
            assert result["passed"] is True, (gate, result)
            assert result["failure"] is None and result["counterexample"] is None, result
    return gates


@pytest.mark.parametrize("reference", [EVENT_FSM, RECONCILER], ids=["event-fsm", "reconciler"])
def test_distinct_architectures_pass_each_gate(reference):
    report = grade_design_kernel_task(TASK, reference)
    gates = _results(report, set())
    assert gates[FUZZ]["checks_run"] == 20
    assert report["coverage"] == ["SAMPLED(20)"]
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"


def test_public_export_does_not_leak_references_or_verifier(tmp_path):
    manifest = export_design_kernel_task(TASK, tmp_path)
    destination = tmp_path / TASK_ID
    assert Path(manifest["export_dir"]) == destination
    files = {"prompt": "prompt.md", "contract": "contract.py", "solution": "solution.py"}
    assert {p.name for p in destination.iterdir()} == {"task_public.json", *files.values()}
    for output, source in (("contract.py", "contract.py"), ("prompt.md", "prompt.md"),
                           ("solution.py", "solution_starter.py")):
        assert (destination / output).read_bytes() == (TASK / source).read_bytes()
    public = json.loads((destination / "task_public.json").read_text(encoding="utf-8"))
    assert public == {
        "task_format": "v2_design_kernel", "track": "B", "task_id": TASK_ID,
        "origin_date": "2026-11-25", "family": "multiplayer_room_authority", "tier": 3,
        "quadrant": "client_interaction", "max_wall_seconds": 60.0, "files": files,
    }


def test_brief_is_outcomes_not_implementation():
    prompt = (TASK / "prompt.md").read_text(encoding="utf-8").lower()
    assert len(prompt.splitlines()) <= 30
    assert not re.search(r"^\s*\|.*\|\s*$|```|transition (?:table|matrix)", prompt, re.M)
    assert not re.search(r"\d|reference_|fuzz|verifier|epoch|reconciler|state machine|"
                         r"timer heap|mutex|asyncio|priority queue|hash set", prompt)
    for concept in ("ready", "host", "reconnect", "turn", "action id", "afk", "bounded", "settle"):
        assert concept in prompt


def test_contract_only_exposes_the_physical_world():
    tree = ast.parse((TASK / "contract.py").read_text(encoding="utf-8"))
    classes = {c.name: c for c in tree.body if isinstance(c, ast.ClassDef)}
    expected = {
        "PlayerEvent": {"time_s", "player_id", "kind", "action_id", "turn_number", "target_player_id"},
        "ConnectionEvent": {"time_s", "player_id", "kind"},
        "WorldBackend": {"now", "emit_room_state", "notify_player"},
        "MultiplayerRoomController": {"__init__", "on_player_event", "on_connection_event", "on_clock_tick"},
    }
    assert set(classes) == set(expected)
    assert all(isinstance(node, (ast.ClassDef, ast.Import, ast.ImportFrom, ast.Expr)) for node in tree.body)
    for name, cls in classes.items():
        fields = {node.target.id for node in cls.body if isinstance(node, ast.AnnAssign)}
        methods = [node for node in cls.body if isinstance(node, ast.FunctionDef)]
        assert fields | {fn.name for fn in methods} == expected[name]
        if name.endswith("Event"):
            decorator, = cls.decorator_list
            assert isinstance(decorator, ast.Call) and decorator.func.id == "dataclass"
            assert any(kw.arg == "frozen" and kw.value.value is True for kw in decorator.keywords)
        for fn in methods:
            assert all(isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                       and (isinstance(node.value.value, str) or node.value.value is Ellipsis)
                       for node in fn.body), fn.name


# Produce independent complete submissions with one realistic defect each.
# Only the submissions are mutated. All verdicts use the normal black-box path;
# no test reads or monkeypatches a running controller's state.
MUTANTS = {
    "split-brain": (
        ("        self.host = None\n        self.phase", "        self.host = None\n        self.host_grants = set()\n        self.phase"),
        ("if self.host is None:\n            self.host = next((p for p in self.seats if self._online(p)), None)",
         "if self.host is None:\n            self.host = next((p for p in self.seats if self._online(p)), None)\n"
         "            self.host_grants.add(self.host)"),
        ('event.kind == "host_kick" and player == self.host', 'event.kind == "host_kick" and player in self.host_grants'),
    ),
    "out-of-turn": (("player == self.active and event.turn_number == self.epoch", "event.turn_number == self.epoch"),),
    "duplicate-action": (("event.action_id and event.action_id not in self.used", "event.action_id"),),
    "stale-turn": (("player == self.active and event.turn_number == self.epoch", "player == self.active"),),
    "zero-grace": (("GRACE = 6.0", "GRACE = 0.0"),),
    "whole-room-pause": (
        ('elif event.kind == "turn_action" and self.phase == "playing":',
         'elif (event.kind == "turn_action" and self.phase == "playing"\n'
         '                  and all(self._online(p) for p in self.seats)):'),
    ),
    "afk-deadlock": (('self._arm(now + self.MOVE_TIME, "turn", self.epoch)', 'pass  # move timer was never armed'),),
    "headless-after-drop": (
        ("        self.host = None\n        self.phase", "        self.host = None\n        self.election_disabled = False\n        self.phase"),
        ("if self.host is None:", "if self.host is None and not self.election_disabled:"),
        ("for player in expired:\n            self.returning", "for player in expired:\n"
         "            if player == self.host:\n                self.election_disabled = True\n            self.returning"),
    ),
}


def _mutant(tmp_path, variant):
    source = EVENT_FSM.read_text(encoding="utf-8")
    for old, new in MUTANTS[variant]:
        assert source.count(old) == 1, old
        source = source.replace(old, new)
    output = tmp_path / "solution.py"
    output.write_text(source, encoding="utf-8")
    return output


@pytest.mark.parametrize(("variant", "failures"), [
    ("split-brain", {SAFETY: "former host still had lobby permissions", HEALING: "former host still had lobby permissions"}),
    ("out-of-turn", {SAFETY: "unexpected action log change", FUZZ: "unexpected action log change"}),
    ("duplicate-action", {SAFETY: "duplicate action ID", FUZZ: "duplicate action ID"}),
    ("stale-turn", {SAFETY: "unexpected action log change", HEALING: "unexpected action log change",
                    FUZZ: "unexpected action log change"}),
    ("zero-grace", {USABILITY: "brief lobby disconnect", FUZZ: "brief disconnect"}),
    ("whole-room-pause", {USABILITY: "legal current-turn move was blocked", FUZZ: "legal current-turn move was blocked"}),
    ("afk-deadlock", {HEALING: "AFK turn never advanced", FUZZ: "no progress on an AFK turn"}),
    ("headless-after-drop", {HEALING: "disconnected host was never replaced", FUZZ: "disconnected host was never replaced"}),
], ids=list(MUTANTS))
def test_targeted_faults_fail_the_affected_gates_only(tmp_path, variant, failures):
    gates = _results(grade_design_kernel_task(TASK, _mutant(tmp_path, variant)), failures)
    for gate, reason in failures.items():
        assert reason in gates[gate]["failure"], gates[gate]


def test_fuzz_counterexample_is_replayable_and_seeded(tmp_path):
    submission = _mutant(tmp_path, "out-of-turn")
    replay = []
    for seed in (71, 71, 92):
        report = grade_design_kernel_task(TASK, submission, seed=seed)
        assert report["stats"]["seed"] == seed
        result = _results(report, {SAFETY, FUZZ})[FUZZ]
        assert isinstance(result["counterexample"]["case_seed"], int)
        replay.append(result)
    assert replay[0] == replay[1]
    assert replay[0]["counterexample"]["case_seed"] != replay[2]["counterexample"]["case_seed"]
    assert replay[0]["counterexample"]["trace"] != replay[2]["counterexample"]["trace"]
