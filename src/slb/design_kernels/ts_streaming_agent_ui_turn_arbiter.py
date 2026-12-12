"""Black-box browser, stream and tool driver for the TypeScript turn arbiter."""

from __future__ import annotations

import json
import random
from collections import Counter, deque
from collections.abc import Callable
from pathlib import Path

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession

_FUZZ_CASES = 24


class _Violation(AssertionError):
    def __init__(self, reason: str, expected: object, observed: object) -> None:
        super().__init__(reason)
        self.expected = expected
        self.observed = observed


def _tool(id: str, *, approval: bool = False, name: str = "shipment lookup") -> dict:
    return {"id": id, "name": name, "approval": approval}


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


class _UI:
    """Compare public snapshots and every world call, never candidate internals.

    Scenarios script only observable outcomes. Equivalent orderings of independent
    world calls and approval cards are accepted, but duplicates aren't.
    """

    def __init__(self, session: ProcessSession, idle_ms: int, seed: int) -> None:
        self.session = session
        self.idle = idle_ms
        self.trace: deque[dict] = deque(maxlen=32)
        self.last = {"queued": [], "turns": []}
        self.queued: list[str] = []
        self.turns: dict[str, dict] = {}
        self.count = 0
        self.prefix = f"{seed:x}"

    def start(self) -> None:
        self._check({"start": {"idleMs": self.idle}}, (), "new conversation is not empty")

    def _check(self, request: dict, calls: tuple, reason: str) -> None:
        self.trace.append(request)
        try:
            response = self.session.call(request)
        except ProcessKernelError as exc:
            raise _Violation("arbiter raised an error", "successful event handling", str(exc)) from exc
        if response.get("ok") is not True or not isinstance(response.get("calls"), list):
            raise InvalidCandidate("malformed harness response")
        observed_calls = response["calls"]
        if Counter(map(_json, calls)) != Counter(map(_json, observed_calls)):
            raise _Violation(reason, {"calls": calls}, {"calls": observed_calls})
        expected = {"queued": self.queued, "turns": list(self.turns.values())}
        published = response.get("views")
        if not isinstance(published, list):
            raise InvalidCandidate("malformed harness publications")
        expected_json = _json(expected)
        unchanged = _json(self.last) == expected_json
        for view in published:
            # Treat the approval cards as unordered; transcript and queue are ordered.
            if isinstance(view, dict) and isinstance(view.get("turns"), list):
                for turn in view["turns"]:
                    if isinstance(turn, dict) and isinstance(turn.get("approvals"), list):
                        turn["approvals"].sort(key=_json)
            # A no-op event must not transiently publish a wrong view, even if it
            # immediately tries to overwrite it with the correct one.
            if unchanged and _json(view) != expected_json:
                raise _Violation(reason, {"view": expected}, {"view": view})
        if published:
            self.last = published[-1]
        if _json(self.last) != expected_json:
            raise _Violation(reason, {"view": expected}, {"view": self.last})

    def event(self, kind: str, *, calls: tuple = (), reason: str, **fields: object) -> dict:
        self.count += 1
        event = {"eid": f"{self.prefix}/{self.count}", "kind": kind, **fields}
        self._check({"event": event}, calls, reason)
        return event

    def replay(self, event: dict) -> None:
        self._check({"event": event}, (), "replayed event changed the transcript or repeated a world call")

    def begin(self, turn: str) -> None:
        if turn in self.queued:
            self.queued.remove(turn)
        self.turns[turn] = {"id": turn, "text": "", "status": "running", "approvals": [], "results": {}}

    def finish(self, turn: str, status: str = "complete") -> None:
        self.turns[turn].update(status=status, approvals=[])

    def pending(self, turn: str, *tools: dict) -> None:
        self.turns[turn]["approvals"] = sorted(tools, key=_json)

    def text(self, turn: str, text: str) -> None:
        self.turns[turn]["text"] = text

    def result(self, turn: str, tool: str, text: str) -> None:
        self.turns[turn]["results"][tool] = text

    def submit(self, turn: str, text: str, *, calls: tuple = (), mode: str = "queue", reason: str) -> dict:
        return self.event("submit", turn=turn, text=text, mode=mode, calls=calls, reason=reason)

    def open(self, turn: str, text: str, *, reason: str = "submitted message did not open a stream") -> dict:
        self.begin(turn)
        return self.submit(turn, text, calls=(("stream", turn, text, 0),), reason=reason)

    def frame(self, turn: str, seq: int, *, calls: tuple = (), reason: str, **frame: object) -> dict:
        return self.event("frame", turn=turn, seq=seq, frame=frame, calls=calls, reason=reason)


def _retired_callbacks(ui: _UI) -> None:
    old, new = "draft", "correction"
    lookup = _tool("lookup")
    notify = _tool("notify", approval=True, name="send notification")
    first = ui.open(old, "Notify the warehouse")
    ui.text(old, "I'll check.")
    ui.frame(old, 1, token="I'll check.", reason="streaming text not visible")
    ui.frame(old, 2, tool=lookup, calls=(("runTool", old, lookup),), reason="independent tool did not launch")
    ui.pending(old, notify)
    ui.frame(old, 3, tool=notify, reason="pending approval not shown")

    ui.finish(old, "cancelled")
    ui.begin(new)
    correction = ui.submit(new, "Notify the carrier instead", mode="interrupt", calls=(
        ("stopStream", old), ("stopTool", old, "lookup"), ("stream", new, "Notify the carrier instead", 0),
    ), reason="correction failed to revoke the old turn's unfinished work")
    ui.text(new, "Carrier: ")
    ui.frame(new, 1, token="Carrier: ", reason="correction did not stream")
    ui.frame(new, 2, tool=lookup, calls=(("runTool", new, lookup),), reason="tool ID could not be reused on a new turn")
    ui.pending(new, notify)
    ui.frame(new, 3, tool=notify, reason="new approval did not remain distinct from the old one")

    ui.frame(old, 4, token="warehouse is open", reason="retired frame changed the transcript")
    ui.event("result", turn=old, tool="lookup", text="old warehouse", reason="retired tool result changed the transcript")
    ui.event("approval", turn=old, tool="notify", allow=True, reason="retired approval executed a tool")
    ui.event("cancel", turn=old, reason="stale cancellation stopped a different turn")
    ui.replay(first)
    ui.replay(correction)
    ui.result(new, "lookup", "carrier assigned")
    ui.event("result", turn=new, tool="lookup", text="carrier assigned", reason="live result was lost after stale callbacks")
    ui.pending(new)
    ui.event("approval", turn=new, tool="notify", allow=False, reason="new approval did not remain actionable")
    ui.finish(new)
    ui.frame(new, 4, done=True, reason="turn did not close after all work settled")


def _approval_fences(ui: _UI) -> None:
    turn = "shipment"
    deny = _tool("send", approval=True, name="send an email")
    approve = _tool("approve", approval=True, name="reserve a loading bay")
    ui.open(turn, "Find the shipment")
    ui.event("approval", turn=turn, tool=deny["id"], allow=True, reason="decision before offer authorized a tool")
    ui.pending(turn, deny)
    ui.frame(turn, 1, tool=deny, reason="unapproved tool executed or its request was not shown")
    ui.event("result", turn=turn, tool=deny["id"], text="premature", reason="premature result changed the transcript")
    ui.pending(turn)
    veto = ui.event("approval", turn=turn, tool=deny["id"], allow=False, reason="denied tool executed or approval stayed open")
    ui.event("approval", turn=turn, tool=deny["id"], allow=True, reason="late approval overrode a denial")
    ui.frame(turn, 1, tool=deny, reason="retransmitted offer reopened a rejected tool")
    ui.replay(veto)

    ui.pending(turn, approve)
    ui.frame(turn, 2, tool=approve, reason="second approval did not appear")
    ui.pending(turn)
    allow = ui.event("approval", turn=turn, tool=approve["id"], allow=True,
                     calls=(("runTool", turn, approve),), reason="live approval failed to execute exactly once")
    ui.replay(allow)
    ui.event("approval", turn=turn, tool=approve["id"], allow=True, reason="repeated approval relaunched a tool")
    ui.frame(turn, 2, tool=approve, reason="replayed offer relaunched approved tool")
    ui.result(turn, approve["id"], "reserved")
    result = ui.event("result", turn=turn, tool=approve["id"], text="reserved", reason="approved result not shown")
    ui.replay(result)
    ui.finish(turn)
    ui.frame(turn, 3, done=True, reason="resolved tools kept the turn open")
    ui.replay(allow)


def _live_input(ui: _UI) -> None:
    a, b, c, d = "translate", "shorten", "export", "change language"
    ui.open(a, "Translate the briefing")
    ui.text(a, "Let me start…")
    ui.frame(a, 1, token="Let me start…", reason="streaming text not visible")
    ui.queued.append(b)
    queued = ui.submit(b, "Give a short version", reason="queued input not visible during streaming")
    ui.replay(queued)
    ui.queued.append(c)
    ui.submit(c, "Prepare the export", reason="second queued input dropped or reordered")
    ui.finish(a, "cancelled")
    ui.begin(d)
    ui.submit(d, "In Japanese, please", mode="interrupt", calls=(
        ("stopStream", a), ("stream", d, "In Japanese, please", 0),
    ), reason="correction did not preempt streaming or preserve queued input")
    ui.finish(d)
    ui.begin(b)
    ui.frame(d, 1, done=True, calls=(("stream", b, "Give a short version", 0),), reason="queued input did not start after correction")
    ui.finish(b, "cancelled")
    ui.begin(c)
    cancel = ui.event("cancel", turn=b, calls=(("stopStream", b), ("stream", c, "Prepare the export", 0)),
                      reason="cancel did not hand off to the next queued request")
    ui.replay(cancel)
    ui.finish(c)
    ui.frame(c, 1, done=True, reason="final queued request did not complete")


def _parallel_work(ui: _UI) -> None:
    turn = "arrival"
    approval = _tool("send", approval=True, name="notify customer")
    first, second = _tool("a"), _tool("b", name="find carrier")
    ui.open(turn, "When will it arrive?")
    ui.pending(turn, approval)
    ui.frame(turn, 1, tool=approval, reason="approval not independently available")
    ui.frame(turn, 2, tool=first, calls=(("runTool", turn, first),), reason="pending approval blocked unrelated tool")
    ui.frame(turn, 3, tool=second, calls=(("runTool", turn, second),), reason="executing tool blocked another independent tool")
    ui.text(turn, "Checking both…")
    ui.frame(turn, 4, token="Checking both…", reason="tool work blocked stream rendering")
    ui.result(turn, "b", "carrier found")
    ui.event("result", turn=turn, tool="b", text="carrier found", reason="out-of-order result did not show immediately")
    ui.frame(turn, 5, done=True, reason="stream end discarded pending tools or approvals")
    ui.queued.append("next")
    ui.submit("next", "Check another shipment", reason="pending tools blocked queued input")
    ui.finish(turn, "cancelled")
    ui.begin("next")
    ui.event("cancel", turn=turn, calls=(("stopTool", turn, "a"), ("stream", "next", "Check another shipment", 0)),
             reason="pending approval blocked cancellation or wrong work was stopped")


def _resume_with_approval(ui: _UI) -> None:
    turn = "walkthrough"
    gated = _tool("notify", approval=True, name="notify the gate crew")
    lookup = _tool("lookup")
    ui.open(turn, "Find gate assignments")
    ui.text(turn, "Gate ")
    one = ui.frame(turn, 1, token="Gate ", reason="prefix missing before disconnect")
    ui.pending(turn, gated)
    ui.frame(turn, 2, tool=gated, reason="approval missing before disconnect")
    ui.frame(turn, 3, tool=lookup, calls=(("runTool", turn, lookup),), reason="lookup did not start")
    ui.frame(turn, 5, token=" ready 🚚", reason="out-of-order suffix became visible through a gap")
    down = ui.event("link", online=False, reason="disconnect changed the visible reply or work")
    ui.queued.append("next")
    ui.submit("next", "Which gate next?", reason="offline queued input was not accepted")
    ui.result(turn, "lookup", "crew located")
    ui.event("result", turn=turn, tool="lookup", text="crew located", reason="offline tool result was dropped")
    up = ui.event("link", online=True, calls=(("stream", turn, "Find gate assignments", 3),),
                  reason="reconnect did not resume from the contiguous cursor or lost pending work")
    ui.replay(down)
    ui.replay(up)
    ui.event("link", online=True, reason="redundant online notice opened a second subscription")
    ui.replay(one)
    ui.frame(turn, 1, token="Gate ", reason="replayed text was appended twice")
    ui.frame(turn, 3, tool=lookup, reason="replayed offer executed twice")
    ui.text(turn, "Gate 4 ready 🚚")
    ui.frame(turn, 4, token="4", reason="continuation lost the buffered suffix across disconnect")
    ui.frame(turn, 6, done=True, reason="stream completion withdrew a still-live approval")
    ui.event("link", online=False, reason="disconnect lost a pending approval after stream end")
    ui.event("link", online=True, reason="reconnect reopened an already finished stream")
    ui.event("link", online=False, reason="disconnect changed an ended stream's still-live work")
    ui.pending(turn)
    ui.event("approval", turn=turn, tool="notify", allow=True, calls=(("runTool", turn, gated),),
             reason="live offline approval failed to launch")
    ui.result(turn, "notify", "crew notified")
    ui.finish(turn)
    ui.event("result", turn=turn, tool="notify", text="crew notified",
             reason="offline result did not resolve the turn or started queued streaming offline")
    ui.begin("next")
    ui.event("link", online=True, calls=(("stream", "next", "Which gate next?", 0),),
             reason="reconnect did not start the waiting turn")


def _silent_work(ui: _UI) -> None:
    turn, next_turn = "status", "follow-up"
    gated = _tool("notify", approval=True, name="send notification")
    hung = _tool("lookup")
    ui.open(turn, "Check both deliveries")
    ui.pending(turn, gated)
    ui.frame(turn, 1, tool=gated, reason="approval not shown")
    ui.event("clock", now=2, reason="work expired before its deadline")
    ui.frame(turn, 2, tool=hung, calls=(("runTool", turn, hung),), reason="tool did not launch")
    ui.frame(turn, 3, done=True, reason="stream end ignored unfinished tool work")
    ui.queued.append(next_turn)
    ui.submit(next_turn, "Check tomorrow too", reason="hung tool blocked input")
    ui.event("clock", now=ui.idle - 1, reason="work timed out prematurely")
    ui.pending(turn)
    ui.event("clock", now=ui.idle, reason="expired approval was not withdrawn independently")
    ui.event("approval", turn=turn, tool="notify", allow=True, reason="expired approval executed a tool")
    ui.event("clock", now=ui.idle + 1, reason="tool deadline was not measured from its own launch")
    ui.finish(turn)
    ui.begin(next_turn)
    tick = ui.event("clock", now=ui.idle + 2, calls=(
        ("stopTool", turn, "lookup"), ("stream", next_turn, "Check tomorrow too", 0),
    ), reason="silent tool did not release the queued turn")
    ui.replay(tick)
    ui.event("result", turn=turn, tool="lookup", text="too late", reason="expired tool changed the final transcript")
    ui.finish(next_turn)
    ui.frame(next_turn, 1, done=True, reason="queued turn could not finish after recovery")


def _silent_stream(ui: _UI) -> None:
    turn = "progress"
    running = _tool("lookup")
    gated = _tool("notify", approval=True, name="notify the driver")
    ui.open(turn, "Check progress")
    ui.event("clock", now=3, reason="stream expired before its idle limit")
    ui.frame(turn, 1, tool=running, calls=(("runTool", turn, running),), reason="lookup did not start")
    ui.pending(turn, gated)
    ui.frame(turn, 2, tool=gated, reason="approval not shown")
    ui.text(turn, "Made progress")
    ui.frame(turn, 3, token="Made progress", reason="reply prefix not shown")
    ui.event("clock", now=ui.idle, reason="cursor progress did not extend stream deadline")
    ui.frame(turn, 5, token=" but missing a chunk", reason="stream skipped a sequence gap")
    ui.event("link", online=False, reason="disconnect lost active work")
    ui.queued.append("follow-up")
    ui.submit("follow-up", "Report again", reason="offline queue not visible")
    ui.event("clock", now=ui.idle + 2, reason="stream timed out too early while offline")
    ui.finish(turn, "timed_out")
    ui.event("clock", now=ui.idle + 3, calls=(("stopStream", turn), ("stopTool", turn, "lookup")),
             reason="silent stream did not time out and stop work while offline")
    ui.event("approval", turn=turn, tool="notify", allow=True, reason="timed-out turn accepted a decision")
    ui.begin("follow-up")
    ui.event("link", online=True, calls=(("stream", "follow-up", "Report again", 0),),
             reason="reconnected session resumed a timed-out stream instead of queued input")


def _interleave(ui: _UI, rng: random.Random) -> None:
    """Generate causal waves, then permute arrivals within each wave's barriers.

    A scripted contiguous prefix and known result barriers supply the oracle;
    there is no competing implementation of the candidate's scheduler.
    """
    now = 0
    past: list[dict] = []
    for wave, exit_mode in enumerate(rng.sample(["done", "cancel", "interrupt", "expire"], 4)):
        turn, queued, correction = (f"{ui.prefix}:{wave}:{role}" for role in ("send", "next", "fix"))
        text, next_text = f"Inspect route {rng.randrange(1, 200)}", "Get the next route"
        gated = _tool(rng.choice(("notify", "__proto__", "constructor")), approval=True, name="notify the crew")
        open_tool = _tool(rng.choice(("lookup", "toString")))
        tail = rng.choice((" ↗", " llegó", " 🚧", "\u2028ready", ""))
        head = rng.choice(("Gate", "状态", "Status:\n"))
        past.append(ui.open(turn, text))
        previous = past[:-1]

        def tick(delta: int) -> None:
            nonlocal now
            now += delta
            past.append(ui.event("clock", now=now, reason="work expired prematurely in an interleaving"))

        def offer_early() -> None:
            past.append(ui.frame(turn, 3, tool=open_tool, reason="out-of-order tool ran before missing frames"))

        def token_early() -> None:
            past.append(ui.frame(turn, 4, token=tail, reason="out-of-order token rendered before its prefix"))

        def on_submit() -> None:
            ui.queued.append(queued)
            past.append(ui.submit(queued, next_text, reason="queued input was dropped in an interleaving"))

        def stale() -> None:
            if wave:
                old = f"{ui.prefix}:{wave - 1}:send"
                ui.event("result", turn=old, tool=open_tool["id"], text="late result", reason="stale result crossed turns")
            ui.replay(rng.choice(previous or past))

        actions = [offer_early, token_early, on_submit, stale, lambda: tick(rng.randint(0, 2))]
        rng.shuffle(actions)
        for action in actions:
            action()
        ui.text(turn, head)
        past.append(ui.frame(turn, 1, token=head, reason="first contiguous token was not shown"))
        past.append(ui.event("link", online=False, reason="disconnect changed unfinished work"))
        if rng.choice((True, False)):
            tick(rng.randint(0, 2))
            stale()
        past.append(ui.event("link", online=True, calls=(("stream", turn, text, 1),),
                             reason="resume skipped the missing tool offer"))
        ui.frame(turn, 4, token=tail, reason="replayed out-of-order token changed the transcript")
        ui.pending(turn, gated)
        ui.text(turn, head + tail)
        past.append(ui.frame(turn, 2, tool=gated, calls=(("runTool", turn, open_tool),),
                             reason="gap fill lost token ordering, parallel launch, or approval"))
        ui.frame(turn, 3, tool=open_tool, reason="duplicate tool frame caused a second launch")

        allow = (exit_mode == "done") if wave == 0 else rng.choice((True, False))
        settle_lookup = exit_mode == "done" or rng.choice((True, False))

        def decide() -> None:
            ui.pending(turn)
            past.append(ui.event("approval", turn=turn, tool=gated["id"], allow=allow,
                                 calls=(("runTool", turn, gated),) if allow else (),
                                 reason="live decision executed the wrong work"))
            ui.event("approval", turn=turn, tool=gated["id"], allow=not allow,
                     reason="contradictory late decision changed resolved authorization")

        def deliver_lookup() -> None:
            tool_id = open_tool["id"]
            ui.result(turn, tool_id, "location found")
            result = ui.event("result", turn=turn, tool=tool_id, text="location found",
                              reason="valid tool result not visible")
            past.append(result)
            if rng.choice((True, False)):
                ui.replay(result)

        # Leave some approvals open through retirement, and reorder the live
        # decision, result and clock rather than only permuting stale callbacks.
        decided = exit_mode == "done" or rng.choice((True, False))
        actions = [stale, lambda: tick(rng.randint(0, 2))]
        if decided:
            actions.append(decide)
        if settle_lookup:
            actions.append(deliver_lookup)
        rng.shuffle(actions)
        for action in actions:
            action()
        stopping = [("stopStream", turn)]
        if not settle_lookup:
            stopping.append(("stopTool", turn, open_tool["id"]))
        if decided and allow:
            stopping.append(("stopTool", turn, gated["id"]))
        ready = (("stream", queued, next_text, 0),)
        if exit_mode == "done":
            if allow and rng.choice((True, False)):
                ui.frame(turn, 5, done=True, reason="done crossed an outstanding tool result")
                ui.result(turn, gated["id"], "crew notified")
                ui.finish(turn)
                ui.begin(queued)
                ui.event("result", turn=turn, tool=gated["id"], text="crew notified", calls=ready,
                         reason="result after stream end did not release the queue")
            else:
                if allow:
                    ui.result(turn, gated["id"], "crew notified")
                    ui.event("result", turn=turn, tool=gated["id"], text="crew notified", reason="live result disappeared")
                ui.finish(turn)
                ui.begin(queued)
                ui.frame(turn, 5, done=True, calls=ready, reason="completed stream did not release queued work")
        elif exit_mode == "cancel":
            ui.finish(turn, "cancelled")
            ui.begin(queued)
            ui.event("cancel", turn=turn, calls=(*stopping, *ready), reason="cancel failed under interleaving")
        elif exit_mode == "interrupt":
            ui.finish(turn, "cancelled")
            ui.begin(correction)
            past.append(ui.submit(correction, "Use the east gate instead", mode="interrupt", calls=(
                *stopping, ("stream", correction, "Use the east gate instead", 0),
            ), reason="correction failed to replace only the active turn"))
            ui.finish(correction)
            ui.begin(queued)
            ui.frame(correction, 1, done=True, calls=ready, reason="correction discarded queued input")
        else:
            now += ui.idle
            ui.finish(turn, "timed_out")
            ui.begin(queued)
            ui.event("clock", now=now, calls=(*stopping, *ready), reason="hung stream failed to release the queue")

        ui.event("approval", turn=turn, tool=gated["id"], allow=True, reason="old approval affected the next turn")
        ui.frame(turn, 5, token="late!", reason="old token crossed into the next turn")
        ui.event("result", turn=turn, tool=open_tool["id"], text="stale", reason="old result affected the next turn")
        ui.replay(rng.choice(past))
        ui.finish(queued)
        ui.frame(queued, 1, done=True, reason="queue got stuck after interleaving")


_Case = Callable[[_UI], None]


def _run_gate(stage: Path, cases: list[tuple[str, int, int, _Case]]) -> dict:
    result = {"passed": True, "checks_run": 0, "failure": None, "counterexample": None}
    for name, seed, idle, case in cases:
        with ProcessSession(["node", "harness.ts"], cwd=stage) as session:
            ui = _UI(session, idle, seed)
            result["checks_run"] += 1
            try:
                ui.start()
                case(ui)
            except _Violation as exc:
                if result["passed"]:
                    result.update(passed=False, failure=str(exc), counterexample={
                        "scenario": name, "case_seed": seed, "trace": list(ui.trace),
                        "expected": exc.expected, "observed": exc.observed,
                    })
    return result


def _fuzz_case(seed: int, ui: _UI) -> None:
    _interleave(ui, random.Random(seed))


@register_design_kernel("ts_streaming_agent_ui_turn_arbiter")
class TsStreamingAgentUiTurnArbiter:
    name = "ts_streaming_agent_ui_turn_arbiter"

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        if not (stage / "harness.ts").is_file():
            raise FileNotFoundError("missing staged harness.ts")
        seeds = random.Random(seed).sample(range(1 << 32), _FUZZ_CASES)
        return {
            "gate1_safety": _run_gate(stage, [
                ("approval-fences", 11, 17, _approval_fences),
                ("retired-callbacks", 12, 15, _retired_callbacks),
            ]),
            "gate2_usability": _run_gate(stage, [
                ("live-input", 21, 12, _live_input),
                ("parallel-work", 22, 9, _parallel_work),
            ]),
            "gate3_self_healing": _run_gate(stage, [
                ("resume-with-approval", 31, 14, _resume_with_approval),
                ("silent-work", 32, 9, _silent_work),
                ("silent-stream", 33, 11, _silent_stream),
            ]),
            "gate4_fuzz_interleaving": _run_gate(stage, [
                ("interleaved-replies", case_seed, 8 + case_seed % 12,
                 lambda ui, s=case_seed: _fuzz_case(s, ui))
                for case_seed in seeds
            ]),
        }
