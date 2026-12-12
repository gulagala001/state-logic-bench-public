"""Open-design integration checks for the agent/subagent physical-world task.

All behavioral verdicts come from grading single-file submissions. The faulty
variants below interpose only on contestant-visible physical I/O.
"""

import ast
import json
import re
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


TASK_ID = "b21_agent_subagent_orchestration"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
MAILBOX = "references/reference_event_mailbox.py"
RECONCILER = "references/reference_reconciler.py"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


def _gates(report, verdict):
    expected = ("PASS", 1, "COMPLETED") if verdict == "PASS" else ("FAIL", 0, "COUNTEREXAMPLE_FOUND")
    assert (report["verdict"], report["score"], report["termination_reason"]) == expected, report
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    # No gate gets a placeholder result because an earlier gate failed.
    for name, result in gates.items():
        assert result["checks_run"] > 0, (name, result)
        if result["passed"]:
            assert result["failure"] is None and result["counterexample"] is None
        else:
            assert isinstance(result["failure"], str) and result["failure"].strip(), (name, result)
            example = result["counterexample"]
            assert example and example.get("scenario"), (name, result)
            assert isinstance(example.get("trace"), list) and example["trace"], (name, result)
    return gates


@pytest.mark.parametrize("reference", [MAILBOX, RECONCILER])
def test_two_architectures_pass_every_gate(reference):
    report = grade_design_kernel_task(TASK, TASK / reference)
    gates = _gates(report, "PASS")
    assert all(result["passed"] for result in gates.values()), report
    assert gates[FUZZ]["checks_run"] == 20
    assert report["coverage"] == ["SAMPLED(20)"]
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    assert report["official_eligible"] is False


def test_exact_public_export(tmp_path):
    manifest = export_design_kernel_task(TASK, tmp_path)
    dest = tmp_path / TASK_ID
    assert Path(manifest["export_dir"]) == dest
    expected = {"prompt": "prompt.md", "contract": "contract.py", "solution": "solution.py"}
    assert {p.name for p in dest.iterdir()} == {"task_public.json", *expected.values()}
    for name in expected.values():
        original = TASK / ("solution_starter.py" if name == "solution.py" else name)
        assert (dest / name).read_bytes() == original.read_bytes()
    public = json.loads((dest / "task_public.json").read_text(encoding="utf-8"))
    assert public["task_id"] == TASK_ID and public["track"] == "B"
    assert public["files"] == expected
    assert "private_anchor" not in public and "design_kernel_spec" not in public


def test_public_brief_is_not_an_implementation_recipe():
    prompt = (TASK / "prompt.md").read_text(encoding="utf-8").lower()
    # World inputs and the desired outcomes are fair game, the verifier and
    # an internal state machine for contestants to transcribe are not.
    assert not re.search(r"^\s*\|.*\|\s*$|```(?:mermaid|python)|transition (?:matrix|table)", prompt, re.M)
    assert not re.search(
        r"reference_(?:event_mailbox|reconciler)|gate[1-4]_|20[- ]seeds?|"
        r"asyncio\.(?:lock|queue)|collections\.deque|generation counter|epoch token", prompt,
    )
    for concern in ("worker", "cancel", "redirect"):
        assert concern in prompt


def test_thin_contract_contains_only_world_records_and_physical_io():
    tree = ast.parse((TASK / "contract.py").read_text(encoding="utf-8"))
    classes = {c.name: c for c in tree.body if isinstance(c, ast.ClassDef)}
    assert set(classes) == {"UserMessage", "WorkerEvent", "WorldBackend", "SubagentOrchestrator"}
    expected = {
        "UserMessage": {"time_s", "msg_id", "kind", "text", "topic", "topics", "ref_worker_label", "answer"},
        "WorkerEvent": {"time_s", "worker_id", "kind", "text", "question", "result", "error"},
        "WorldBackend": {"max_concurrent_workers", "spawn_worker", "stop_worker", "send_to_worker", "reply_to_user", "now"},
        "SubagentOrchestrator": {"__init__", "on_user_message", "on_worker_event", "on_clock_tick"},
    }
    for name, members in expected.items():
        cls = classes[name]
        fields = {e.target.id for e in cls.body if isinstance(e, ast.AnnAssign)}
        methods = [e for e in cls.body if isinstance(e, (ast.FunctionDef, ast.AsyncFunctionDef))]
        assert fields | {m.name for m in methods} == members
        # No reference orchestration or transition rules in the protocol.
        for method in methods:
            assert all(isinstance(stmt, ast.Pass) or (
                isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
                and (stmt.value.value is Ellipsis or isinstance(stmt.value.value, str))
            ) for stmt in method.body), method.name


# Each submission appends a fault adapter to a good, self-contained design.
# Interpose at the physical boundary, not on a reference's data structures.
_ADAPTER = """
from dataclasses import replace

GoodDesign = SubagentOrchestrator


class WorldAdapter:
    def __init__(self, real):
        self.real = real
        self.retired = set()

    @property
    def max_concurrent_workers(self):
        return self.real.max_concurrent_workers

    def now(self):
        return self.real.now()

    def spawn_worker(self, topic, instruction, *, key=None):
        return self.real.spawn_worker(topic, instruction, key=key)

    def stop_worker(self, worker_id, *, graceful=True):
        self.retired.add(worker_id)
        return self.real.stop_worker(worker_id, graceful=graceful)

    def send_to_worker(self, worker_id, message):
        return self.real.send_to_worker(worker_id, message)

    def reply_to_user(self, text, *, kind, facts=None):
        return self.real.reply_to_user(text, kind=kind, facts=facts)


class SubagentOrchestrator:
    adapter = WorldAdapter

    def __init__(self, world):
        self.io = self.adapter(world)
        self.design = GoodDesign(self.io)

    def on_user_message(self, msg):
        self.design.on_user_message(msg)

    def on_worker_event(self, event):
        self.design.on_worker_event(event)

    def on_clock_tick(self, now_s):
        self.design.on_clock_tick(now_s)
"""


_STALE_FORWARDER = """
class SubagentOrchestrator(SubagentOrchestrator):
    def on_worker_event(self, event):
        # A second artifact-notification path lacks the normal retirement guard.
        if event.kind == "completed" and event.worker_id in self.io.retired:
            self.io.reply_to_user(event.result, kind="alert")
        self.design.on_worker_event(event)
"""


def _submission(tmp_path, fault):
    candidate = tmp_path / "submission.py"
    source = (TASK / MAILBOX).read_text(encoding="utf-8")
    candidate.write_text(source + _ADAPTER + fault, encoding="utf-8")
    return candidate


def test_fuzz_counterexample_replays_through_grader(tmp_path):
    candidate = _submission(tmp_path, _STALE_FORWARDER)
    failures = []
    for seed in (71, 71, 92):
        report = grade_design_kernel_task(TASK, candidate, seed=seed)
        result = _gates(report, "FAIL")[FUZZ]
        assert not result["passed"], report
        assert report["stats"]["seed"] == seed
        failures.append(result)
    assert failures[0] == failures[1]
    assert failures[0]["counterexample"]["trace"] != failures[2]["counterexample"]["trace"]


# Mix command and observation faults. None know the grader's topics, trace
# order, worker IDs, scenario names, deadlines, or the reference's fields.
_SERIAL = """
class SingleSlot(WorldAdapter):
    @property
    def max_concurrent_workers(self):
        return 1

SubagentOrchestrator.adapter = SingleSlot
"""

_RESET = """
class GroupStop(WorldAdapter):
    def __init__(self, real):
        super().__init__(real)
        self.running = {}

    def spawn_worker(self, topic, instruction, *, key=None):
        worker = super().spawn_worker(topic, instruction, key=key)
        self.running[worker] = topic
        return worker

    def stop_worker(self, worker_id, *, graceful=True):
        super().stop_worker(worker_id, graceful=graceful)
        self.running.pop(worker_id, None)

class SubagentOrchestrator(SubagentOrchestrator):
    adapter = GroupStop

    def on_user_message(self, msg):
        # Queued work has no process to stop. A stop on any *running* worker
        # is incorrectly scoped to its whole process group.
        if msg.kind == "cancel_topic" and msg.topic in self.io.running.values():
            msg = replace(msg, kind="cancel_all")
        self.design.on_user_message(msg)

    def on_worker_event(self, event):
        if event.kind in ("completed", "failed", "stopped"):
            self.io.running.pop(event.worker_id, None)
        self.design.on_worker_event(event)
"""

_SWALLOWED_FAILURE = """
class SwallowFailedBatch(WorldAdapter):
    def reply_to_user(self, text, *, kind, facts=None):
        # A success-only report publisher silently drops a partial failure.
        if kind == "summary" and facts and facts.get("failed"):
            return
        super().reply_to_user(text, kind=kind, facts=facts)

SubagentOrchestrator.adapter = SwallowFailedBatch
"""

_LOST_CLARIFICATION = """
class SubagentOrchestrator(SubagentOrchestrator):
    def on_worker_event(self, event):
        if event.kind != "need_input":
            self.design.on_worker_event(event)
"""

_LOST_ANSWER = """
class LocalAnswersOnly(WorldAdapter):
    def send_to_worker(self, worker_id, message):
        # The answer made it to the conversation UI but never to the worker.
        pass

SubagentOrchestrator.adapter = LocalAnswersOnly
"""

_NO_REAPER = """
class ClockNeverAdvances(WorldAdapter):
    def now(self):
        return 0.0

class SubagentOrchestrator(SubagentOrchestrator):
    adapter = ClockNeverAdvances

    def on_clock_tick(self, now_s):
        self.design.on_clock_tick(self.io.now())
"""


_SPURIOUS_SUCCESS = """
class OptimisticReport(WorldAdapter):
    def reply_to_user(self, text, *, kind, facts=None):
        if kind in ("status", "summary"):
            facts = dict(facts, completed=[*facts["completed"], "unverified attachments"])
        super().reply_to_user(text, kind=kind, facts=facts)

SubagentOrchestrator.adapter = OptimisticReport
"""

_OVER_QUOTA = """
class OffByOnePool(WorldAdapter):
    @property
    def max_concurrent_workers(self):
        return self.real.max_concurrent_workers + 1

    def spawn_worker(self, topic, instruction, *, key=None):
        try:
            return super().spawn_worker(topic, instruction, key=key)
        except Exception:
            # Fire-and-forget launcher optimistically records a worker even
            # when the physical spawn was refused. Must not erase the violation.
            return "dispatch-pending"

SubagentOrchestrator.adapter = OffByOnePool
"""

_DOUBLE_DISPATCH = """
class EagerRetry(WorldAdapter):
    def spawn_worker(self, topic, instruction, *, key=None):
        worker = super().spawn_worker(topic, instruction, key=key)
        # A notification retry path re-executes instead of returning the receipt.
        super().spawn_worker(topic, instruction, key=key)
        return worker

SubagentOrchestrator.adapter = EagerRetry
"""

_STALE_STATUS = """
class TerminalOnlyProjection(WorldAdapter):
    def reply_to_user(self, text, *, kind, facts=None):
        if kind == "status":
            facts = dict(facts, active=[])
        super().reply_to_user(text, kind=kind, facts=facts)

SubagentOrchestrator.adapter = TerminalOnlyProjection
"""


def _check_violation(gates, name, evidence):
    result = gates[name]
    assert not result["passed"], (name, result)
    assert re.search(evidence, result["failure"], re.I), result


@pytest.mark.parametrize(("fault", "gate", "evidence"), [
    pytest.param(_SPURIOUS_SUCCESS, SAFETY, r"completed", id="fabricated-completion"),
    pytest.param(_OVER_QUOTA, SAFETY, r"pool limit|quota|capacity", id="pool-error-swallowed"),
    pytest.param(_DOUBLE_DISPATCH, SAFETY, r"duplicate execution|double dispatch", id="duplicate-execution"),
    pytest.param(_STALE_STATUS, USABILITY, r"active", id="stale-live-status"),
    pytest.param(_SWALLOWED_FAILURE, HEALING, r"final summary|failure report", id="no-summary-after-failure"),
    pytest.param(_STALE_FORWARDER, SAFETY, r"stale|late|retired", id="unfenced-result-forwarding"),
    pytest.param(_SERIAL, USABILITY, r"parallel|overlap|independent", id="serialized-workers"),
    pytest.param(_RESET, USABILITY, r"sibling|unaffected", id="global-reset"),
    pytest.param(_LOST_CLARIFICATION, USABILITY, r"input|question|clarif", id="lost-worker-question"),
    pytest.param(_LOST_ANSWER, USABILITY, r"clarification", id="clarification-never-delivered"),
    pytest.param(_NO_REAPER, HEALING, r"hung|silent|reap|timeout", id="silent-worker-never-reaped"),
])
def test_faulty_design_fails_target_gate(tmp_path, fault, gate, evidence):
    report = grade_design_kernel_task(TASK, _submission(tmp_path, fault))
    gates = _gates(report, "FAIL")
    _check_violation(gates, gate, evidence)
    if fault == _NO_REAPER:
        # Both clean shutdown of a failed pool and autonomous recovery require this.
        _check_violation(gates, SAFETY, evidence)
