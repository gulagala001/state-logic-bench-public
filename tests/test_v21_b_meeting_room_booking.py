"""Exercise the room-calendar task through production Track B export and grading."""

import ast
import json
import re
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


TASK_ID = "b21_meeting_room_booking_arbiter"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
INDEXED = TASK / "references" / "reference_indexed.py"
JOURNAL = TASK / "references" / "reference_journal.py"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


def _gates(report, verdict):
    status = {
        "PASS": ("PASS", 1, "COMPLETED", None),
        "FAIL": ("FAIL", 0, "COUNTEREXAMPLE_FOUND", "GATE_FAILED"),
    }[verdict]
    assert tuple(report[key] for key in ("verdict", "score", "termination_reason", "error_kind")) == status, report
    assert report["official_eligible"] is False
    assert report["isolation_mode"] == "trusted_local_subprocess"
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for name, gate in gates.items():
        # All four gates must run, even when another has already failed.
        assert gate["checks_run"] > 0, (name, gate)
        if gate["passed"]:
            assert gate["failure"] is gate["counterexample"] is None, (name, gate)
        else:
            assert isinstance(gate["failure"], str) and gate["failure"].strip(), (name, gate)
            example = gate["counterexample"]
            assert example and example.get("scenario"), (name, gate)
            assert isinstance(example.get("trace"), list) and example["trace"], (name, gate)
    assert report["coverage"] == [f"SAMPLED({gates[FUZZ]['checks_run']})"]
    primary = next((name for name in GATES if not gates[name]["passed"]), None)
    if primary is None:
        assert report["counterexample"] is None
        assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    else:
        assert report["counterexample"] == {**gates[primary]["counterexample"], "gate": primary}
        assert report["error_message"] == gates[primary]["failure"]
    return gates


@pytest.mark.parametrize("reference", [INDEXED, JOURNAL], ids=lambda path: path.stem)
def test_both_architectures_pass_all_four_gates(reference):
    gates = _gates(grade_design_kernel_task(TASK, reference), "PASS")
    assert all(gate["passed"] for gate in gates.values()), gates
    assert gates[FUZZ]["checks_run"] >= 20


def test_public_export_has_exact_allowlist_and_metadata(tmp_path):
    manifest = export_design_kernel_task(TASK, tmp_path)
    dest = tmp_path / TASK_ID
    files = {"prompt": "prompt.md", "contract": "contract.py", "solution": "solution.py"}
    assert set(tmp_path.iterdir()) == {dest}
    assert {file.name for file in dest.iterdir()} == {"task_public.json", *files.values()}
    for name in files.values():
        original = TASK / ("solution_starter.py" if name == "solution.py" else name)
        public_file = dest / name
        assert public_file.is_file() and not public_file.is_symlink()
        assert public_file.read_bytes() == original.read_bytes()
    private = json.loads((TASK / "task.json").read_bytes())
    public = json.loads((dest / "task_public.json").read_bytes())
    public_keys = {
        "task_format", "track", "task_id", "origin_date", "family", "tier", "quadrant", "max_wall_seconds",
    }
    assert public == {**{key: private[key] for key in public_keys}, "files": files}
    assert (public["task_format"], public["track"], public["task_id"]) == ("v2_design_kernel", "B", TASK_ID)
    assert (public["origin_date"], public["family"], public["tier"], public["quadrant"]) == (
        "2026-11-26", "meeting_room_booking_arbiter", 3, "business_collab_server",
    )
    assert manifest == {**public, "export_dir": str(dest)}
    for path in dest.iterdir():
        assert not re.search(
            r"design_kernel_spec|private_anchor|reference_\w+|gate[1-4]_|\b(?:verifier|grader|fuzz|case_seed)\b|"
            r"competing_claims|protected_extension|replay_fence|maintenance_override|"
            r"productive_changes|no_show_recovery|maintenance_recovery|seeded_interleaving",
            path.read_text(encoding="utf-8"), re.I,
        ), path.name


_POLICY_RECIPE = re.compile(
    r"\b(?:\d+(?:\.\d+)?|one|two|three|five|ten|fifteen|twenty|thirty|sixty)[ -]*"
    r"(?:ms|seconds?|minutes?|hours?|ticks?|seeds?)\b|"
    r"\b(?:interval tree|heaps?|heapq|bisect|sweep line|tombstones?|event sourcing|"
    r"append-only journal|generation counter)\b",
    re.I,
)


def test_brief_leaves_internal_design_and_check_in_policy_open():
    prompt = (TASK / "prompt.md").read_text(encoding="utf-8").lower()
    assert len(prompt.splitlines()) <= 32
    assert not re.search(r"^\s*\|.*\||```|transition (?:matrix|table)|\bstates\s*[:=]", prompt, re.M)
    assert not _POLICY_RECIPE.search(prompt)
    for concern in ("room", "check in", "grace", "maintenance", "reschedule", "retries"):
        assert concern in prompt


_RECORDS = {
    "BookingRequest": "request_id room organizer start_s end_s",
    "BookingAction": "action_id booking_id organizer",
    "BookingChange": "action_id booking_id organizer room start_s end_s",
    "MaintenanceWindow": "action_id window_id room start_s end_s",
    "MaintenanceEnd": "action_id window_id room",
}
_PROTOCOLS = {
    "WorldBackend": {
        "emit_room_schedule": "bookings",
        "reply_request": "request_id accepted message",
        "notify_organizer": "organizer booking_id message",
    },
    "MeetingRoomBookingArbiter": {
        "__init__": "world",
        "on_booking_request": "request",
        "on_check_in": "action",
        "on_cancel": "action",
        "on_change": "change",
        "on_maintenance_start": "window",
        "on_maintenance_end": "end",
        "on_clock_tick": "now_s",
    },
}


def _statements(node):
    return node.body[1:] if ast.get_docstring(node) is not None else node.body


def test_thin_contract_contains_only_world_records_and_ports():
    contract = (TASK / "contract.py").read_text(encoding="utf-8")
    assert not _POLICY_RECIPE.search(contract)
    tree = ast.parse(contract)
    imports, classes = [], {}
    for node in _statements(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and all(alias.asname is None for alias in node.names)
            imports.extend((node.module, alias.name) for alias in node.names)
        else:
            assert isinstance(node, ast.ClassDef) and node.name not in classes
            classes[node.name] = node
    assert sorted(imports) == [
        ("__future__", "annotations"), ("dataclasses", "dataclass"), ("typing", "Any"), ("typing", "Protocol"),
    ]
    assert classes.keys() == _RECORDS.keys() | _PROTOCOLS.keys()
    for name, fields in _RECORDS.items():
        cls = classes[name]
        assert not cls.bases and not cls.keywords
        assert [ast.unparse(d) for d in cls.decorator_list] == ["dataclass(frozen=True)"]
        members = _statements(cls)
        assert all(
            isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is None
            for node in members
        )
        assert [node.target.id for node in members] == fields.split()
    for name, signatures in _PROTOCOLS.items():
        cls = classes[name]
        assert [ast.unparse(base) for base in cls.bases] == ["Protocol"]
        assert not cls.decorator_list and not cls.keywords
        methods = _statements(cls)
        assert all(isinstance(method, ast.FunctionDef) for method in methods)
        assert len(methods) == len(signatures) and {method.name for method in methods} == signatures.keys()
        for method in methods:
            args = method.args
            assert not (args.posonlyargs or args.vararg or args.kwonlyargs or args.kwarg or args.defaults)
            assert [arg.arg for arg in args.args] == ["self", *signatures[method.name].split()]
            assert not method.decorator_list and method.returns is not None
            body = _statements(method)
            assert len(body) == 1 and (
                isinstance(body[0], ast.Pass)
                or isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant) and body[0].value.value is Ellipsis
            ), method.name


# Keep mutation details in candidate construction. The worker grades these
# single-file variants via the real contract, with no instrumentation or
# reliance on private verifier state. Each anchor must match exactly once.
def _mutant(tmp_path, changes):
    source = INDEXED.read_text(encoding="utf-8")
    for old, new in changes:
        assert source.count(old) == 1, old
        source = source.replace(old, new, 1)
    submission = tmp_path / "solution.py"
    submission.write_text(source, encoding="utf-8")
    return submission


_OVERLAPPING_REQUESTS = (
    (
        "elif not self._available(request.room, request.start_s, request.end_s):",
        "elif any(  # Facilities blocks checked, but not today's reservations.\n"
        "            request.start_s < outage.end_s and outage.start_s < request.end_s\n"
        "            for outage in self._windows.get(request.room, {}).values()\n"
        "        ):",
    ),
)

_EXTENSION_BLEED = (
    (
        "elif not self._available(room, start, end, ignore=booking):",
        "# For extensions, the check incorrectly uses the old end.\n"
        "        elif not self._available(\n"
        "            room, start, booking.end_s if booking.checked_in else end, ignore=booking\n"
        "        ):",
    ),
)

_REPLAYED_CANCEL = (
    (
        "        self._seen: set[str] = set()\n",
        "        self._seen: set[str] = set()\n"
        "        self._canceled_slots = {}\n",
    ),
    (
        "    def on_cancel(self, action: BookingAction) -> None:\n"
        "        if not self._claim(action.action_id):\n"
        "            return\n",
        "    def on_cancel(self, action: BookingAction) -> None:\n"
        "        if not self._claim(action.action_id):\n"
        "            # A downstream cache invalidation wrongly resolves the old\n"
        "            # reservation to the latest occupant of that room/slot.\n"
        "            old = self._canceled_slots.get(action.action_id)\n"
        "            if old is not None:\n"
        "                occupant = next(self._overlapping_bookings(old.room, old.start_s, old.end_s), None)\n"
        "                if occupant is not None:\n"
        "                    self._remove_booking(occupant)\n"
        "                    self._publish()\n"
        "            return\n",
    ),
    (
        "            self._remove_booking(booking)\n"
        '            self._reply(action.action_id, True, "Reservation canceled.", changed=True)\n',
        "            self._canceled_slots[action.action_id] = booking\n"
        "            self._remove_booking(booking)\n"
        '            self._reply(action.action_id, True, "Reservation canceled.", changed=True)\n',
    ),
)

_IGNORED_MAINTENANCE = (
    (
        "        ) and not any(\n"
        "            start_s < window.end_s and window.start_s < end_s\n"
        "            for window in self._windows.get(room, {}).values()\n"
        "        )\n",
        "        )  # Outages evict current bookings but are never consulted for new ones.\n",
    ),
)

_GHOST_HOLD = (
    (
        "        self._arm(deadline, booking)\n",
        "        self._arm(booking.end_s, booking)  # Timer never frees a no-show before natural end.\n",
    ),
)

_LATE_REVIVAL = (
    (
        "        self._seen: set[str] = set()\n",
        "        self._seen: set[str] = set()\n"
        "        self._released = {}\n",
    ),
    (
        "                if now_s < record.end_s:\n"
        "                    no_shows.append(record)\n",
        "                if now_s < record.end_s:\n"
        "                    self._released[record.booking_id] = record\n"
        "                    no_shows.append(record)\n",
    ),
    (
        "        booking = self._owned(action.booking_id, action.organizer)\n"
        "        if booking is None:\n"
        '            self._reply(action.action_id, False, "No live booking of yours matches that ID.")\n'
        "        elif self._now < booking.start_s:\n",
        "        booking = self._owned(action.booking_id, action.organizer)\n"
        "        released = self._released.get(action.booking_id)\n"
        "        if booking is None and released is not None and released.organizer == action.organizer:\n"
        "            if self._now < released.end_s:\n"
        "                # Rehydrate the expired agenda entry on a late arrival.\n"
        "                self._install_booking(replace(released, checked_in=True))\n"
        '                self._reply(action.action_id, True, "Checked in.", changed=True)\n'
        "                return\n"
        "        if booking is None:\n"
        '            self._reply(action.action_id, False, "No live booking of yours matches that ID.")\n'
        "        elif self._now < booking.start_s:\n",
    ),
)


_EXTENSION_IGNORES_OUTAGE = (
    (
        "elif not self._available(room, start, end, ignore=booking):",
        "# The edit path consults existing meetings but forgets facilities.\n"
        "        elif any(other is not booking for other in self._overlapping_bookings(room, start, end)):",
    ),
)

_LOOKAHEAD_LIMITED_MOVES = (
    (
        "            valid = self._new_interval(start, end)\n",
        "            # The room-change UI incorrectly caps moves to the next hour.\n"
        "            valid = self._new_interval(start, end) and (room == booking.room or start < self._now + 3600)\n",
    ),
)


@pytest.mark.parametrize(("changes", "gate", "scenario"), [
    pytest.param(_EXTENSION_IGNORES_OUTAGE, SAFETY, "extension_into_outage", id="edit-ignores-outage"),
    pytest.param(_LOOKAHEAD_LIMITED_MOVES, USABILITY, "productive_changes", id="cross-room-moves-rejected-too-far-ahead"),
])
def test_gates_catch_outage_bypass_and_overcautious_moves(tmp_path, changes, gate, scenario):
    submission = _mutant(tmp_path, changes)
    gates = _gates(grade_design_kernel_task(TASK, submission), "FAIL")
    assert not gates[gate]["passed"], gates
    assert gates[gate]["counterexample"]["scenario"] == scenario, gates[gate]


@pytest.mark.parametrize(("changes", "failed_gate", "scenario"), [
    pytest.param(_OVERLAPPING_REQUESTS, SAFETY, "competing_claims", id="overlapping-claims"),
    pytest.param(_EXTENSION_BLEED, SAFETY, "protected_extension", id="extension-bleeds-into-next-meeting"),
    pytest.param(_REPLAYED_CANCEL, SAFETY, "replay_fence", id="replayed-cancel-deletes-replacement"),
    pytest.param(_IGNORED_MAINTENANCE, SAFETY, "maintenance_override", id="maintenance-not-enforced"),
    pytest.param(_GHOST_HOLD, HEALING, "no_show_recovery", id="ghost-reservation-until-natural-end"),
    pytest.param(_LATE_REVIVAL, HEALING, "no_show_recovery", id="late-check-in-restores-expired-booking"),
])
def test_realistic_broken_designs_fail_in_deterministic_and_fuzz_gates(tmp_path, changes, failed_gate, scenario):
    submission = _mutant(tmp_path, changes)
    gates = _gates(grade_design_kernel_task(TASK, submission), "FAIL")
    deterministic = gates[failed_gate]
    assert not deterministic["passed"], gates
    assert deterministic["counterexample"]["scenario"] == scenario, deterministic
    fuzz = gates[FUZZ]
    assert not fuzz["passed"], gates
    assert fuzz["counterexample"]["scenario"] == "seeded_interleaving", fuzz


# A room-directory migration left one partition without its reservations
# index. The faulty branch is chosen by delivered room IDs, not by reading
# the grader seed or replaying a canned answer.
_PARTIAL_ROOM_INDEX = (
    (
        "elif not self._available(request.room, request.start_s, request.end_s):",
        "elif (\n"
        "            not (request.room.startswith('room-') and request.room[-1] in '0246')\n"
        "            and not self._available(request.room, request.start_s, request.end_s)\n"
        "        ):",
    ),
)


def test_seeded_fuzz_counterexample_replays_through_grader(tmp_path):
    submission = _mutant(tmp_path, _PARTIAL_ROOM_INDEX)

    def run(seed):
        report = grade_design_kernel_task(TASK, submission, seed=seed)
        assert report["stats"]["seed"] == seed
        gates = _gates(report, "FAIL")
        assert {name for name, gate in gates.items() if not gate["passed"]} == {FUZZ}, gates
        fuzz = gates[FUZZ]
        example = fuzz["counterexample"]
        assert example["scenario"] == "seeded_interleaving"
        assert type(example["case_seed"]) is int
        assert "overlapping bookings" in fuzz["failure"], fuzz
        return fuzz

    first = run(71)
    assert first == run(71)
    other = run(92)
    assert first["counterexample"]["case_seed"] != other["counterexample"]["case_seed"]
    assert first["counterexample"]["trace"] != other["counterexample"]["trace"]
    assert first["failure"] != other["failure"]  # Different offending rooms, not just different seed labels.
