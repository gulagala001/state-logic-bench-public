"""Grade complete incident router submissions at the public callback/I/O boundary."""

import ast
import json
import re
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


TASK_ID = "b21_incident_escalation_router"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
EVENT_TIMERS = TASK / "references" / "reference_event_timers.py"
RECONCILER = TASK / "references" / "reference_reconciler.py"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


def _gates(report, verdict):
    if verdict == "PASS":
        assert (report["verdict"], report["score"], report["termination_reason"]) == (
            "PASS", 1, "COMPLETED",
        ), report
        assert report["error_kind"] is report["counterexample"] is None
        assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    else:
        assert (report["verdict"], report["score"], report["termination_reason"]) == (
            "FAIL", 0, "COUNTEREXAMPLE_FOUND",
        ), report
        assert report["error_kind"] == "GATE_FAILED", report
    assert report["official_eligible"] is False
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for name, result in gates.items():
        assert result["checks_run"] > 0, (name, result)
        if result["passed"]:
            assert result["failure"] is result["counterexample"] is None, (name, result)
        else:
            assert isinstance(result["failure"], str) and result["failure"].strip(), (name, result)
            example = result["counterexample"]
            assert example and example.get("scenario"), (name, result)
            assert isinstance(example.get("trace"), list) and example["trace"], (name, result)
    assert report["coverage"] == [f"SAMPLED({gates[FUZZ]['checks_run']})"]
    return gates


@pytest.mark.parametrize("reference", [EVENT_TIMERS, RECONCILER], ids=lambda p: p.stem)
def test_two_architectures_pass_every_gate(reference):
    gates = _gates(grade_design_kernel_task(TASK, reference), "PASS")
    assert all(result["passed"] for result in gates.values())
    assert gates[FUZZ]["checks_run"] == 20


def test_exact_public_export(tmp_path):
    manifest = export_design_kernel_task(TASK, tmp_path)
    dest = tmp_path / TASK_ID
    assert {p.name for p in dest.iterdir()} == {"task_public.json", "prompt.md", "contract.py", "solution.py"}
    for name, source in {
        "prompt.md": "prompt.md", "contract.py": "contract.py", "solution.py": "solution_starter.py",
    }.items():
        assert (dest / name).read_bytes() == (TASK / source).read_bytes()
    public = json.loads((dest / "task_public.json").read_text(encoding="utf-8"))
    assert public == {
        "task_format": "v2_design_kernel", "track": "B", "task_id": TASK_ID,
        "origin_date": "2026-11-25", "family": "incident_escalation_router", "tier": 3,
        "quadrant": "business_collab_server", "max_wall_seconds": 60.0,
        "files": {"prompt": "prompt.md", "contract": "contract.py", "solution": "solution.py"},
    }
    assert manifest == {**public, "export_dir": str(dest)}


def test_brief_describes_outcomes_not_a_routing_recipe():
    prompt = (TASK / "prompt.md").read_text(encoding="utf-8").lower()
    assert len(prompt.splitlines()) <= 30
    assert not re.search(r"^\s*\|.*\||```|transition (?:matrix|table)|\bstates\s*[:=]", prompt, re.M)
    assert not re.search(
        r"\d|reference_|gate[1-4]|verifier|fuzz|state machine|"
        r"heapq|priority queue|timer heap|event mailbox|reconciler|"
        r"generation counter|epoch token|tombstone|asyncio|mutex|"
        r"\b(?:one|two|three|five|ten|thirty|sixty)[ -](?:seconds?|minutes?|ticks?)\b",
        prompt,
    )
    for concept in ("fingerprint", "primary", "secondary", "manager", "snooze", "ack", "resolv", "shift", "replay"):
        assert concept in prompt


_RECORDS = {
    "AlertSignal": {"time_s", "event_id", "service", "fingerprint", "severity", "kind"},
    "ResponderAction": {"time_s", "action_id", "incident_key", "responder", "kind", "snooze_seconds"},
    "ShiftUpdate": {"time_s", "service", "tier", "responder"},
}
_PROTOCOLS = {
    "WorldBackend": {"now", "page", "emit_incident_view"},
    "IncidentRouter": {"__init__", "on_alert", "on_responder_action", "on_shift_update", "on_clock_tick"},
}


def _is_docstring(node):
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def _is_stub_statement(node):
    return isinstance(node, ast.Pass) or _is_docstring(node) or (
        isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and node.value.value is Ellipsis
    )


def test_contract_has_only_world_records_and_io_stubs():
    tree = ast.parse((TASK / "contract.py").read_text(encoding="utf-8"))
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    assert set(classes) == set(_RECORDS) | set(_PROTOCOLS)
    assert all(isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef)) or _is_docstring(node)
               for node in tree.body)
    assert sum(isinstance(node, ast.ClassDef) for node in tree.body) == len(classes)
    for name, fields in _RECORDS.items():
        cls = classes[name]
        assert not cls.bases
        assert [ast.unparse(decorator) for decorator in cls.decorator_list] == ["dataclass(frozen=True)"]
        definitions = [node for node in cls.body if not _is_docstring(node)]
        assert all(isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) for node in definitions)
        assert {node.target.id for node in definitions} == fields
        assert len(definitions) == len(fields)
        for node in definitions:
            if node.target.id == "snooze_seconds":
                assert isinstance(node.value, ast.Constant) and node.value.value == 0.0
            else:
                assert node.value is None
    for name, methods in _PROTOCOLS.items():
        cls = classes[name]
        assert [ast.unparse(base) for base in cls.bases] == ["Protocol"]
        assert not cls.decorator_list
        definitions = [node for node in cls.body if not _is_docstring(node)]
        assert all(isinstance(node, ast.FunctionDef) for node in definitions)
        assert {node.name for node in definitions} == methods
        assert len(definitions) == len(methods)
        for fn in definitions:
            assert not fn.decorator_list and all(_is_stub_statement(node) for node in fn.body), fn.name


def test_solution_starter_exposes_incident_router():
    tree = ast.parse((TASK / "solution_starter.py").read_text(encoding="utf-8"))
    cls, = (node for node in tree.body if isinstance(node, ast.ClassDef))
    assert cls.name == "IncidentRouter"
    assert {node.name for node in cls.body if isinstance(node, ast.FunctionDef)} == _PROTOCOLS[cls.name]


# Every faulty submission starts from the same event-timer design. Append a
# complete router that interposes on public callbacks or physical I/O only.
_ADAPTER = """
EventTimerRouter = IncidentRouter


class WorldAdapter:
    def __init__(self, world):
        self.world = world

    def now(self):
        return self.world.now()

    def page(self, responder, incident_key, tier, reason):
        self.world.page(responder, incident_key, tier, reason)

    def emit_incident_view(self, incidents):
        self.world.emit_incident_view(incidents)


class IncidentRouter:
    world_adapter = WorldAdapter

    def __init__(self, world):
        self.io = self.world_adapter(world)
        self.router = EventTimerRouter(self.io)

    def on_alert(self, signal):
        self.router.on_alert(signal)

    def on_responder_action(self, action):
        self.router.on_responder_action(action)

    def on_shift_update(self, update):
        self.router.on_shift_update(update)

    def on_clock_tick(self, now_s):
        self.router.on_clock_tick(now_s)
"""

_SPAM = """
class PageLedger(WorldAdapter):
    def __init__(self, world):
        super().__init__(world)
        self.keys = {}
        self.primary = {}

    def emit_incident_view(self, incidents):
        super().emit_incident_view(incidents)
        self.keys = {(row["service"], row["fingerprint"]): key for key, row in incidents.items()}

    def page(self, responder, incident_key, tier, reason):
        super().page(responder, incident_key, tier, reason)
        if tier == "primary":
            self.primary[incident_key] = (responder, incident_key, tier, reason)


class IncidentRouter(IncidentRouter):
    world_adapter = PageLedger

    def __init__(self, world):
        super().__init__(world)
        self.event_ids = set()

    def on_alert(self, signal):
        # The monitoring bridge deduplicates delivery IDs, but a fresh
        # firing for an ongoing incident mistakenly triggers another page.
        key = self.io.keys.get((signal.service, signal.fingerprint))
        if signal.kind == "firing" and signal.event_id not in self.event_ids and key in self.io.primary:
            self.io.page(*self.io.primary[key])
        self.event_ids.add(signal.event_id)
        super().on_alert(signal)
"""

_ACK_NOT_ROUTED = """
class IncidentRouter(IncidentRouter):
    def on_responder_action(self, action):
        # The responder UI accepts the acknowledgement, but its dispatch
        # bridge forwards resolve and snooze only.
        if action.kind != "ack":
            super().on_responder_action(action)
"""

_STALE_ROSTER = """
class IncidentRouter(IncidentRouter):
    def __init__(self, world):
        super().__init__(world)
        self.loaded_slots = set()

    def on_shift_update(self, update):
        # A worker caches its initial roster; slot refreshes are lost.
        slot = (update.service, update.tier)
        if slot not in self.loaded_slots:
            self.loaded_slots.add(slot)
            super().on_shift_update(update)
"""

_PERMANENT_MUTE = """
class IncidentRouter(IncidentRouter):
    def __init__(self, world):
        super().__init__(world)
        self.already_sent = set()

    def on_alert(self, signal):
        # A producer dedup key is scoped to the fingerprint's lifetime
        # rather than to one occurrence, so flapping faults go unheard.
        if signal.kind == "firing":
            pair = (signal.service, signal.fingerprint)
            if pair in self.already_sent:
                return
            self.already_sent.add(pair)
        super().on_alert(signal)
"""

_GHOST = """
class UncancelledRetry(WorldAdapter):
    def __init__(self, world):
        super().__init__(world)
        self.live = {}
        self.sent = {}
        self.retry_queue = []

    def page(self, responder, incident_key, tier, reason):
        super().page(responder, incident_key, tier, reason)
        self.sent[incident_key] = (responder, incident_key, tier, reason)

    def emit_incident_view(self, incidents):
        super().emit_incident_view(incidents)
        # Closing an incident retires its record, but an old provider
        # retry is left in a separate outbox with no lifecycle check.
        for key in self.live:
            if key not in incidents and key in self.sent:
                self.retry_queue.append(self.sent.pop(key))
        self.live = dict(incidents)


class IncidentRouter(IncidentRouter):
    world_adapter = UncancelledRetry

    def on_clock_tick(self, now_s):
        queued, self.io.retry_queue = self.io.retry_queue, []
        for packet in queued:
            self.io.page(*packet)
        super().on_clock_tick(now_s)
"""

_ESCALATION_BLACK_HOLE = """
class LostEscalationDelivery(WorldAdapter):
    def page(self, responder, incident_key, tier, reason):
        # The primary connector works but the escalation connector has no
        # delivery route; the caller sees normal return for either connector.
        if tier == "primary":
            super().page(responder, incident_key, tier, reason)


IncidentRouter.world_adapter = LostEscalationDelivery
"""


def _submission(tmp_path, name, fault):
    candidate = tmp_path / f"{name}.py"
    source = EVENT_TIMERS.read_text(encoding="utf-8")
    candidate.write_text(source + _ADAPTER + fault, encoding="utf-8")
    return candidate


# Map every failed gate to the behavioral evidence expected in that gate.
# Overlaps are intentional: for example, a lost ack also breaks snoozing and
# can page an acknowledged sibling while the untouched incident escalates.
@pytest.mark.parametrize(("name", "fault", "violations"), [
    ("storm-spam", _SPAM, {
        SAFETY: ("storm", "duplicate page at primary"),
        HEALING: ("silence", "duplicate page at primary"),
        FUZZ: ("interleave", "duplicate page at primary"),
    }),
    ("lost-ack", _ACK_NOT_ROUTED, {
        SAFETY: ("storm", "after ack"),
        USABILITY: ("snooze_and_isolation", "duplicate page after snooze"),
        HEALING: ("silence", "after ack"),
        FUZZ: ("interleave", "after ack"),
    }),
    ("stale-roster", _STALE_ROSTER, {
        USABILITY: ("handoff", "off-shift page"),
        FUZZ: ("interleave", "off-shift page"),
    }),
    ("permanently-muted-fingerprint", _PERMANENT_MUTE, {
        SAFETY: ("reopen_before_clock", "no primary page"),
        USABILITY: ("next_occurrence", "no primary page"),
        FUZZ: ("interleave", "no primary page"),
    }),
    ("ghost-provider-retry", _GHOST, {
        SAFETY: ("storm", "page with no live incident"),
        USABILITY: ("snooze_and_isolation", "page with no live incident"),
        HEALING: ("silence", "page with no live incident"),
        FUZZ: ("interleave", "page with no live incident"),
    }),
    ("no-escalation-delivery", _ESCALATION_BLACK_HOLE, {
        USABILITY: ("handoff", "never escalated to secondary"),
        HEALING: ("silence", "never escalated through the ladder"),
        FUZZ: ("interleave", "never escalated to secondary"),
    }),
], ids=["storm-spam", "lost-ack", "stale-roster", "permanent-mute", "ghost", "liveness"])
def test_faulty_submissions_fail_exact_gates_with_behavioral_evidence(tmp_path, name, fault, violations):
    report = grade_design_kernel_task(TASK, _submission(tmp_path, name, fault))
    gates = _gates(report, "FAIL")
    assert {gate for gate, result in gates.items() if not result["passed"]} == set(violations), gates
    for gate, (scenario, evidence) in violations.items():
        result = gates[gate]
        assert result["counterexample"]["scenario"] == scenario, (gate, result)
        assert evidence in result["failure"], (gate, result)
    first = next(gate for gate in GATES if gate in violations)
    assert report["counterexample"] == {**gates[first]["counterexample"], "gate": first}
    assert report["error_message"] == gates[first]["failure"]


def test_fuzz_counterexample_replays_through_grader(tmp_path):
    candidate = _submission(tmp_path, "fuzz-replay", _SPAM)
    failures = []
    for seed in (71, 71, 92):
        report = grade_design_kernel_task(TASK, candidate, seed=seed)
        assert report["stats"]["seed"] == seed
        result = _gates(report, "FAIL")[FUZZ]
        assert not result["passed"] and "duplicate page at primary" in result["failure"], result
        failures.append(result)
    first, again, other = failures
    assert first == again
    assert first["counterexample"]["case_seed"] != other["counterexample"]["case_seed"]
    assert first["counterexample"]["trace"] != other["counterexample"]["trace"]


def test_snooze_wake_accepts_custom_tier_label_and_owner_or_oncall(tmp_path):
    """Prompt allows notifying the current owner or current on-call on snooze expiry without locking tier wording."""
    override_owner = """
class OwnerWakeWorld(WorldAdapter):
    def __init__(self, inner):
        super().__init__(inner)
        self.owners = {}

    def page(self, responder, incident_key, tier, reason):
        if incident_key in self.owners:
            super().page(self.owners[incident_key], incident_key, "owner", reason)
        else:
            super().page(responder, incident_key, tier, reason)


class IncidentRouter(IncidentRouter):
    world_adapter = OwnerWakeWorld

    def on_responder_action(self, action):
        if action.kind in ("ack", "snooze"):
            self.io.owners[action.incident_key] = action.responder
        super().on_responder_action(action)
"""
    override_reminder = """
class ReminderWorld(WorldAdapter):
    def __init__(self, inner):
        super().__init__(inner)
        self.acked = set()

    def page(self, responder, incident_key, tier, reason):
        if incident_key in self.acked:
            super().page(responder, incident_key, "reminder", reason)
        else:
            super().page(responder, incident_key, tier, reason)


class IncidentRouter(IncidentRouter):
    world_adapter = ReminderWorld

    def on_responder_action(self, action):
        if action.kind == "ack":
            self.io.acked.add(action.incident_key)
        super().on_responder_action(action)
"""
    for name, patch in (("snooze-owner-wake", override_owner), ("snooze-reminder-tier", override_reminder)):
        report = grade_design_kernel_task(TASK, _submission(tmp_path, name, patch))
        assert report["verdict"] == "PASS", (name, report)
