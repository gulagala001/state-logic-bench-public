"""Certify the pool task with exported files and independently staged candidates."""

import ast
import json
import re
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


TASK_ID = "b21_db_connection_pool_lifecycle"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
DISPATCHER = TASK / "references/reference_dispatcher.py"
SLOT_ACTORS = TASK / "references/reference_slot_actors.py"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


def _gates(report, verdict):
    assert report["verdict"] == verdict, report
    assert report["official_eligible"] is False
    assert (report["score"], report["termination_reason"]) == {
        "PASS": (1, "COMPLETED"), "FAIL": (0, "COUNTEREXAMPLE_FOUND"),
    }[verdict]
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for result in gates.values():
        assert result["checks_run"] > 0
        if result["passed"]:
            assert result["failure"] is None and result["counterexample"] is None
        else:
            assert result["failure"]
            assert result["counterexample"]["scenario"] and result["counterexample"]["trace"]
    return gates


@pytest.mark.parametrize("reference", [DISPATCHER, SLOT_ACTORS], ids=["dispatcher", "slot-actors"])
def test_both_references_pass_all_four_gates(reference):
    report = grade_design_kernel_task(TASK, reference)
    gates = _gates(report, "PASS")
    assert all(result["passed"] for result in gates.values())
    n_seeds = gates[FUZZ]["checks_run"]
    assert n_seeds >= 20
    assert report["coverage"] == [f"SAMPLED({n_seeds})"]
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"


def test_export_contains_only_allowlisted_contestant_files(tmp_path):
    manifest = export_design_kernel_task(TASK, tmp_path)
    dest = tmp_path / TASK_ID
    assert Path(manifest["export_dir"]) == dest
    assert set(tmp_path.iterdir()) == {dest}
    public_files = {"prompt": "prompt.md", "contract": "contract.py", "solution": "solution.py"}
    assert {p.name for p in dest.iterdir()} == {"task_public.json", *public_files.values()}
    for name in public_files.values():
        source = TASK / ("solution_starter.py" if name == "solution.py" else name)
        assert (dest / name).read_bytes() == source.read_bytes()
    public = json.loads((dest / "task_public.json").read_text(encoding="utf-8"))
    assert public == {
        "task_format": "v2_design_kernel", "track": "B", "task_id": TASK_ID,
        "origin_date": "2026-11-26", "family": "db_connection_pool_lifecycle", "tier": 3,
        "quadrant": "system_tools_lang", "max_wall_seconds": 60.0, "files": public_files,
    }
    for file in dest.iterdir():
        assert not re.search(r"reference_\w+|gate[1-4]_|case_seed|design_kernel_spec|private_anchor",
                             file.read_text(encoding="utf-8"))
    with pytest.raises(FileExistsError):
        export_design_kernel_task(TASK, tmp_path)


def test_brief_states_goals_without_the_coordinator_design():
    prompt = (TASK / "prompt.md").read_text(encoding="utf-8").lower()
    assert len(prompt.split()) <= 350
    assert not re.search(r"^\s*\|.*\|\s*$|```|transition (?:matrix|table)", prompt, re.M)
    assert not re.search(r"gate[1-4]_|case_seed|verifier|reference_\w+|sequence counter|"
                         r"priority queue|reconcil(?:e|er|iation)|slot actors|heappush", prompt)
    for topic in ("dirty", "health check", "deadline", "arrival order", "transient", "drain"):
        assert topic in prompt


def test_contract_only_defines_physical_inputs_and_callback_ports():
    tree = ast.parse((TASK / "contract.py").read_text(encoding="utf-8"))
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    records = {
        "BorrowRequest": "request_id deadline_s", "ReturnConnection": "request_id connection_id condition",
        "CancelWaiter": "request_id", "BackendResult": "operation_id kind ok connection_id",
    }
    ports = {
        "WorldBackend": "max_connections now open_connection reset_connection close_connection grant_borrow reject_borrow",
        "ConnectionPool": "__init__ on_borrow on_return on_cancel on_backend_result on_drain on_clock_tick",
    }
    assert classes.keys() == records.keys() | ports.keys()
    assert all(isinstance(n, (ast.ClassDef, ast.Import, ast.ImportFrom)) for n in tree.body[1:])
    for name, fields in records.items():
        cls = classes[name]
        assert [ast.unparse(d) for d in cls.decorator_list] == ["dataclass(frozen=True)"]
        assert all(isinstance(n, ast.AnnAssign) for n in cls.body)
        assert [n.target.id for n in cls.body] == fields.split()
    for name, methods in ports.items():
        cls = classes[name]
        assert [ast.unparse(b) for b in cls.bases] == ["Protocol"]
        assert all(isinstance(n, ast.FunctionDef) for n in cls.body)
        assert {fn.name for fn in cls.body} == set(methods.split())
        for fn in cls.body:
            assert all(isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
                       and (isinstance(n.value.value, str) or n.value.value is Ellipsis) for n in fn.body)


# These edits touch a real scheduler and are graded as submissions, not by
# monkeypatching the verifier or comparing any candidate's private state.
def _mutant(tmp_path, replacements):
    source = DISPATCHER.read_text(encoding="utf-8")
    for before, after in replacements:
        assert source.count(before) == 1, before
        source = source.replace(before, after)
    target = tmp_path / "solution.py"
    target.write_text(source, encoding="utf-8")
    return target


DOUBLE_GRANT = ((
    "            self.world.grant_borrow(name, conn)",
    "            reused = next(c for c, s in self._sockets.items() if s.borrower is not None)\n"
    "            self.world.grant_borrow(name, reused)",
),)
SKIP_DIRTY_RESET = (("validate_only=not socket.dirty", "validate_only=True"),)
LEAK_CANCELLED_OPEN = ((
    "                if self._draining:\n                    self.world.close_connection(conn)",
    "                if not self._draining and not self._waiters:\n"
    "                    return  # completion to a disconnected client is never reclaimed\n"
    "                if self._draining:\n                    self.world.close_connection(conn)",
),)
OVERBOOK = ((
    "len(self._sockets) + opening >= self.world.max_connections",
    "len(self._sockets) + opening > self.world.max_connections",
),)
FORGET_RETRY = (("self._retry_at = self.world.now() + 0.25", "self._retry_at = float('inf')"),)
BORROW_DURING_DRAIN = ((
    "        if self._draining:\n            self.world.reject_borrow(name, \"draining\")\n            return",
    "        if self._draining:\n            self._draining = False  # a late borrow inadvertently reopens admission",
),)
GRANT_UNVALIDATED = ((
    "socket.checked_through = -1",
    "socket.checked_through = self._sequence",
),)
KEEP_BROKEN = ((
    "            else:\n                self._close(conn)\n        self._dispatch()",
    "            else:\n                socket.checking = False  # failed maintenance didn't retire the socket\n"
    "        self._dispatch()",
),)

STALE_MAINTENANCE = ((
    "        operation = self._operations.pop(result.operation_id, None)",
    "        operation = self._operations.pop(result.operation_id, None)\n"
    "        if operation is None and result.kind != 'connect':\n"
    "            # Misattribute an old reply using the socket instead of the operation ID.\n"
    "            ticket = next((t for t, (_, c, _) in self._operations.items()\n"
    "                           if c == result.connection_id), None)\n"
    "            operation = self._operations.pop(ticket, None)",
),)


@pytest.mark.parametrize("replacements, primary_gate, message", [
    pytest.param(DOUBLE_GRANT, SAFETY, "double-granted", id="double-grant-one-socket"),
    pytest.param(SKIP_DIRTY_RESET, SAFETY, "without a successful reset", id="skip-dirty-reset"),
    pytest.param(LEAK_CANCELLED_OPEN, USABILITY, "physical connection cap exceeded", id="leak-on-cancel"),
    pytest.param(OVERBOOK, SAFETY, "physical connection cap exceeded", id="exceed-max-connections"),
    pytest.param(FORGET_RETRY, HEALING, "no connect operation", id="no-recovery-after-transient-connect"),
    pytest.param(BORROW_DURING_DRAIN, USABILITY, "during drain", id="serve-new-borrows-during-drain"),
    pytest.param(GRANT_UNVALIDATED, SAFETY, "without a fresh health check", id="skip-fresh-validation"),
    pytest.param(KEEP_BROKEN, HEALING, "on a broken connection", id="keep-socket-after-maintenance-failure"),
    pytest.param(STALE_MAINTENANCE, SAFETY, "unfinished maintenance", id="use-stale-reset-completion"),
])
def test_realistic_defect_fails_target_gate(tmp_path, replacements, primary_gate, message):
    candidate = _mutant(tmp_path, replacements)
    gates = _gates(grade_design_kernel_task(TASK, candidate), "FAIL")
    assert not gates[primary_gate]["passed"] and message in gates[primary_gate]["failure"], gates
    # The three focused gates are ordered by the primary guarantee. A pure
    # driver-recovery bug should not poison preceding healthy-driver cases.
    if primary_gate == HEALING:
        assert gates[SAFETY]["passed"] and gates[USABILITY]["passed"], gates


def test_fuzz_failure_replays_across_isolated_runs(tmp_path):
    candidate = _mutant(tmp_path, FORGET_RETRY)

    def run(seed):
        return _gates(grade_design_kernel_task(TASK, candidate, seed=seed), "FAIL")[FUZZ]

    first = run(4126)
    assert not first["passed"] and first == run(4126)
    second = run(9057)
    assert not second["passed"]
    assert first["counterexample"]["case_seed"] != second["counterexample"]["case_seed"]
    assert first["counterexample"]["trace"] != second["counterexample"]["trace"]
