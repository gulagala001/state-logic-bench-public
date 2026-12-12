"""Black-box v3 Track C certification for a durable agent approval gateway."""

from __future__ import annotations

import signal
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

from slb.program_services import register_program_service
from slb.program_services._v3_helpers import (
    ClockSample,
    ExternalLedgerStub,
    barrier_wave,
    http_json,
    pick_free_port,
    poll_until,
    wait_http_ready,
    with_sigstop_pause,
)
from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext


@dataclass(frozen=True)
class Proposal:
    idempotency_key: str
    tool: str
    arguments: dict[str, Any]
    ttl_seconds: float

    @classmethod
    def new(cls, tool: str, arguments: dict[str, Any], ttl: float = 30) -> Proposal:
        return cls(uuid4().hex, tool, arguments, ttl)

    def submission(self) -> dict[str, Any]:
        return vars(self).copy()

    def execution(self, call_id: str) -> dict[str, Any]:
        return {"id": call_id, "tool": self.tool, "arguments": self.arguments}


def _same_json(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same_json(a[key], b[key]) for key in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same_json(x, y) for x, y in zip(a, b))
    return a == b


def _execute_fixture(method, path, body, stub):
    """An independent idempotent executor; count attempts separately from effects."""
    path = urlsplit(path).path
    if method == "GET" and path.startswith("/executions/"):
        call_id = unquote(path.removeprefix("/executions/"))
    elif method == "POST" and path == "/execute" and isinstance(body, dict):
        call_id = body.get("id")
        if not isinstance(call_id, str) or not call_id:
            return 400, {"error": "missing call id"}
    else:
        return 404, None

    gate = None
    drop = False
    with stub.condition:
        entries = stub.state.setdefault("executions", {})
        previous = entries.get(call_id)
        fault = stub.fault
        mode = fault["mode"] if fault.get("call_id", call_id) == call_id else "ok"
        if mode == "sticky_503":
            status, reply, outcome = 503, {"error": "temporarily unavailable"}, "unavailable"
            gate = fault.get("gate")
        elif previous is not None and mode == "drop_after_commit" and fault.get("withhold_receipts"):
            # Make even a fast reconciliation attempt wait for the restarted gateway.
            status, reply, outcome = 503, {"error": "receipt temporarily unavailable"}, "unavailable"
        elif method == "GET":
            status, reply, outcome = (404, None, "missing") if previous is None else (
                200, previous[1], "found",
            )
        elif previous is not None:
            if not _same_json(body, previous[0]):
                status, reply, outcome = 409, {"error": "inconsistent replay"}, "conflict"
            else:
                status, reply, outcome = 200, previous[1], "replayed"
        else:
            reply = {"execution_id": f"exec-{uuid4().hex}"}
            entries[call_id] = (body, reply)
            status, outcome = 200, "committed"
            drop = mode == "drop_after_commit"
        stub.records.append({"method": method, "id": call_id, "outcome": outcome})
        stub.condition.notify_all()

    # Never hold the ledger lock while the outage response is delayed.
    if gate is not None:
        gate.wait(timeout=5)
    if drop:
        raise ConnectionAbortedError
    return status, reply


def _ok(status: int) -> bool:
    return 200 <= status < 300


def _call_path(call_id: str) -> str:
    return f"/calls/{quote(call_id, safe='')}"


class Scenario:
    def __init__(self, ctx: ProgramServiceContext, executor: ExternalLedgerStub) -> None:
        self.ctx = ctx
        self.executor = executor
        self.port = pick_free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.data_dir = ctx.workdir / "data"
        self.data_dir.mkdir()
        self.expected: dict[str, Proposal] = {}

    def start(self):
        proc = self.ctx.spawn([
            sys.executable, "main.py", "--port", str(self.port),
            "--data-dir", str(self.data_dir), "--executor-url", self.executor.url,
        ], cwd=self.ctx.candidate_dir)
        try:
            wait_http_ready(self.ctx, self.url, proc)
        except HTTPException as exc:
            raise CandidateProgramError(f"Readiness HTTP failed: {exc}") from exc
        return proc

    def request(self, method: str, path: str, body=None):
        try:
            return http_json(self.url, method, path, body=body, timeout=min(2.5, self.ctx.remaining()))
        except (OSError, HTTPException) as exc:
            raise CandidateProgramError(f"{method} {path}: {type(exc).__name__}: {exc}") from exc

    def receipt(self, method: str, path: str, body=None, *, call_id=None):
        status, data = self.request(method, path, body)
        assert _ok(status) and isinstance(data, dict), f"{method} {path}: expected a receipt, got {status} {data!r}"
        assert isinstance(data.get("id"), str) and data["id"], f"{method} {path}: missing call id"
        if call_id is not None:
            assert data["id"] == call_id, f"{method} {path}: returned another call's receipt"
        return data

    def submit(self, proposal: Proposal) -> str:
        data = self.receipt("POST", "/calls", proposal.submission())
        assert data.get("status") == "pending", "a new proposal must await approval"
        return data["id"]

    def inspect(self, call_id: str):
        return self.receipt("GET", _call_path(call_id), call_id=call_id)

    def decide(self, call_id: str, choice: str):
        return self.request("POST", f"{_call_path(call_id)}/{choice}")

    def decision_receipt(self, call_id: str, reply, allowed: set[str]) -> bool:
        status, data = reply
        if not _ok(status):
            return False
        if not isinstance(data, dict) or data.get("id") != call_id:
            raise CandidateProgramError("decision returned the wrong receipt")
        decision = data.get("status")
        if not isinstance(decision, str) or decision not in allowed:
            raise CandidateProgramError(f"decision returned incompatible receipts: {data!r}")
        if decision == "executed":
            self.match_execution(call_id, data, "decision")
        return True

    def require_decision(self, call_id: str, choice: str, reply=None) -> None:
        if reply is None:
            reply = self.decide(call_id, choice)
        allowed = {"approved", "executed"} if choice == "approve" else {"denied"}
        if not self.decision_receipt(call_id, reply, allowed):
            raise CandidateProgramError(f"{choice}: expected a 2xx decision receipt for {call_id}, got {reply!r}")

    def reject_conflict(self, proposal: Proposal, **changes: Any) -> None:
        status, data = self.request("POST", "/calls", {**proposal.submission(), **changes})
        assert not _ok(status), f"conflicting idempotency key reuse succeeded ({', '.join(changes)}): {status} {data!r}"

    def expect_execution(self, call_id: str, proposal: Proposal) -> None:
        assert call_id not in self.expected, "different proposals shared a call id"
        self.expected[call_id] = proposal

    def ledger(self):
        with self.executor.lock:
            return dict(self.executor.state.get("executions", {}))

    def records(self):
        with self.executor.lock:
            return list(self.executor.records)

    def saw(
        self, call_id: str, outcome: str, *, since: int = 0, label: str = "executor", timeout: float = 2.0,
    ) -> None:
        try:
            self.executor.wait_records(
                lambda records: any(r["id"] == call_id and r["outcome"] == outcome for r in records[since:]),
                timeout=min(timeout, self.ctx.remaining()),
            )
        except CandidateProgramError as exc:
            raise CandidateProgramError(f"{label}: no {outcome} event for {call_id}: {exc}") from exc

    def exact_effects(self, *, approved_backlog=()) -> None:
        ledger = self.ledger()
        assert ledger.keys() == self.expected.keys(), "external effects differ from the authorized calls"
        for call_id, proposal in self.expected.items():
            assert _same_json(ledger[call_id][0], proposal.execution(call_id)), (
                "executor received the wrong tool or arguments"
            )
        records = self.records()
        commits = [r["id"] for r in records if r["outcome"] == "committed"]
        assert sorted(commits) == sorted(self.expected), "a call produced more than one irreversible effect"
        posted = {r["id"] for r in records if r["method"] == "POST"}
        assert posted <= self.expected.keys() | set(approved_backlog), "executor received unauthorized work"

    def match_execution(self, call_id: str, data: dict, label: str) -> None:
        recorded = self.ledger().get(call_id)
        assert recorded and _same_json(data.get("execution_id"), recorded[1]["execution_id"]), (
            f"{label}: executed receipt does not match the external ledger"
        )

    def state(self, call_id: str, wanted: str, label: str) -> None:
        actual = self.inspect(call_id)
        assert actual.get("status") == wanted, f"{label}: expected {wanted}, got {actual!r}"
        if wanted == "executed":
            self.match_execution(call_id, actual, label)

    def settled(self, call_id: str, label: str):
        def executed():
            data = self.inspect(call_id)
            if data.get("status") != "executed":
                return False
            self.match_execution(call_id, data, label)
            return data
        return poll_until(self.ctx, executed, timeout=self.ctx.remaining(), interval=0.025, description=label)

    def single_execute(self, call_id: str, label: str, records: list[dict] | None = None) -> None:
        if records is None:
            records = self.records()
        assert sum(r["id"] == call_id and r["method"] == "POST" for r in records) == 1, (
            f"{label}: resent execute for a committed call instead of reconciling"
        )

    def reconcile_lost_reply(self, call_id: str, label: str, *, since: int = 0, lookup: str) -> None:
        def found():
            records = self.records()
            self.single_execute(call_id, label, records)
            return any(r["id"] == call_id and r["outcome"] == "found" for r in records[since:])

        # Require autonomous lookup before even inspecting the call; a read of the
        # API must not be what wakes up reconciliation.
        poll_until(self.ctx, found, timeout=self.ctx.remaining(), interval=0.025, description=f"{label}: {lookup}")
        self.settled(call_id, f"{label}: settle original execution receipt")
        self.single_execute(call_id, label)


def _mark_signal(s: Scenario, label: str, sig: str, boundary: str) -> None:
    cases = s.ctx.details.setdefault("interruptions", {})
    cases.setdefault(label, []).append({"signal": sig, "boundary": boundary})


def _kill(s: Scenario, proc, label: str, boundary: str) -> None:
    killed = s.ctx.sigkill(proc)
    if not killed:
        raise CandidateProgramError(f"{label}: SIGKILL did not reap a live gateway")
    _mark_signal(s, label, "SIGKILL", boundary)


class AgentApprovalGatewaySpec:
    name = "v3_py_fastapi_agent_gateway"
    profile_revisions = {"functional": 2}
    max_in_flight = 8
    crash_scenarios = ("committed_reply_lost", "paused_approved_work")

    def functional(self, ctx: ProgramServiceContext) -> None:
        with ExternalLedgerStub(_execute_fixture) as executor:
            s = Scenario(ctx, executor)
            s.start()
            refund = Proposal.new("refund", {"order": "invoice-24", "cents": 4120})
            call = s.submit(refund)
            s.state(call, "pending", "new call")
            replay = s.receipt("POST", "/calls", refund.submission(), call_id=call)
            assert replay.get("status") == "pending", "submit replay changed the pending receipt"
            s.reject_conflict(refund, arguments={"order": "invoice-24", "cents": 7120})
            s.reject_conflict(refund, tool="email")
            s.reject_conflict(refund, ttl_seconds=refund.ttl_seconds * 2)
            s.state(call, "pending", "conflicting reuse disturbed the original proposal")
            s.exact_effects()
            ctx.checkpoint("submit_and_replay")

            denied = s.submit(Proposal.new("deploy", {"service": "orders", "revision": "b14"}))
            s.require_decision(denied, "deny")
            s.state(denied, "denied", "denial")
            s.decide(denied, "approve")
            s.state(denied, "denied", "approval after denial")
            ctx.checkpoint("final_denial")

            expiring = Proposal.new("email", {"template": "welcome", "recipients": ["ops@example.test"]}, ttl=0.7)
            submitted = ClockSample.now()
            expired = s.submit(expiring)
            accepted = ClockSample.now()
            accepted.wait_elapsed(expiring.ttl_seconds / 2)
            submitted.require_open(expiring.ttl_seconds)
            replayed = ClockSample.now()
            replay = s.receipt("POST", "/calls", expiring.submission(), call_id=expired)
            assert replay.get("status") == "pending", "fractional TTL expired before its deadline"
            # Rejecting a longer TTL must not silently extend the approval window.
            s.reject_conflict(expiring, ttl_seconds=30)
            accepted.wait_elapsed(expiring.ttl_seconds + 0.03)
            replayed.require_open(expiring.ttl_seconds)
            s.decide(expired, "approve")
            s.state(expired, "expired", "approval after expiry")
            s.exact_effects()

            eligible = Proposal.new("email", {"template": "reminder"}, ttl=1.8)
            submitted = ClockSample.now()
            within_window = s.submit(eligible)
            # Past the deadline if rounded down to 1s, but still inside 1.8s.
            ClockSample.now().wait_elapsed(1.2)
            submitted.require_open(eligible.ttl_seconds)
            s.state(within_window, "pending", "inside the fractional approval window")
            s.expect_execution(within_window, eligible)
            submitted.require_open(eligible.ttl_seconds)
            s.require_decision(within_window, "approve")
            s.settled(within_window, "approval inside the fractional window")
            s.exact_effects()
            ctx.checkpoint("expiry")

            s.expect_execution(call, refund)
            s.require_decision(call, "approve")
            s.settled(call, "approved refund")
            s.decide(call, "deny")
            s.state(call, "executed", "denial after execution")
            replay = s.receipt("POST", "/calls", refund.submission(), call_id=call)
            assert replay.get("status") == "executed", "replaying a submission reset an executed call"
            s.exact_effects()
            ctx.checkpoint("confirmed_execution")

            live = Proposal.new("refund", {"order": "live-lost-reply", "cents": 273})
            call = s.submit(live)
            s.expect_execution(call, live)
            executor.set_fault("drop_after_commit", call_id=call)
            s.require_decision(call, "approve")
            s.saw(call, "committed", label="live lost reply", timeout=ctx.remaining())
            s.reconcile_lost_reply(call, "live lost reply", lookup="lookup without restart")
            s.exact_effects()
            ctx.checkpoint("live_lost_reply")

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        with ExternalLedgerStub(_execute_fixture) as executor:
            s = Scenario(ctx, executor)
            s.start()
            for i in range(3):
                deploy = Proposal.new("deploy", {"service": "api", "revision": f"sha-{i}"})
                call = s.submit(deploy)
                choices = ("approve", "deny") * (self.max_in_flight // 2)
                replies = barrier_wave(ctx, [lambda choice=choice: s.decide(call, choice) for choice in choices])
                final = s.inspect(call).get("status")
                if final == "denied":
                    allowed = {"denied"}
                else:
                    assert final in {"approved", "executed"}, "the decision race had no winner"
                    allowed = {"approved", "executed"}
                    s.expect_execution(call, deploy)
                accepted = [s.decision_receipt(call, reply, allowed) for reply in replies]
                winner = "deny" if final == "denied" else "approve"
                assert any(ok and choice == winner for ok, choice in zip(accepted, choices, strict=True)), (
                    "decision race returned no successful receipt from the winning decision"
                )
                if final != "denied":
                    s.settled(call, "approval won the decision race")
            s.exact_effects()
            ctx.checkpoint("competing_decisions")

            email = Proposal.new("email", {"template": "rollout", "flags": {"notify": True}})
            call = s.submit(email)
            s.expect_execution(call, email)
            replies = barrier_wave(ctx, [lambda: s.decide(call, "approve")] * self.max_in_flight)
            accepted = [s.decision_receipt(call, reply, {"approved", "executed"}) for reply in replies]
            assert any(accepted), "duplicate approvals returned no successful decision receipt"
            s.settled(call, "duplicate approvals")
            s.exact_effects()
            ctx.checkpoint("duplicate_approvals")

            backlog = [Proposal.new("refund", {"order": f"backlog-{n}", "cents": n + 1}) for n in range(3)]
            calls = [s.submit(job) for job in backlog]
            gate = threading.Event()
            executor.set_fault("sticky_503", gate=gate)
            # Hold an actual executor reply while other agents and operators use
            # the API. Release the reply, not the outage, after their requests.
            with ThreadPoolExecutor(max_workers=1) as pool:
                blocked = pool.submit(s.decide, calls[0], "approve")
                try:
                    s.saw(calls[0], "unavailable")
                    unaffected = s.submit(Proposal.new("email", {"template": "cancelled"}))
                    s.require_decision(unaffected, "deny")
                    s.state(unaffected, "denied", "operator request during stalled executor reply")
                    s.state(calls[0], "approved", "pending executor reply")
                finally:
                    gate.set()
                s.require_decision(calls[0], "approve", blocked.result(timeout=ctx.remaining()))
            barrier_wave(ctx, [lambda call=call: s.require_decision(call, "approve") for call in calls[1:]])
            for call in calls:
                s.state(call, "approved", "unconfirmed work during executor outage")
            s.decide(calls[0], "deny")
            s.state(calls[0], "approved", "a later denial cannot reverse an approval")
            s.exact_effects(approved_backlog=calls)
            since = len(s.records())
            executor.clear_fault()
            for call, job in zip(calls, backlog, strict=True):
                s.expect_execution(call, job)
                s.saw(call, "committed", since=since, label="outage backlog after executor recovery")
            for call in calls:
                s.settled(call, "outage backlog after executor recovery")
            s.exact_effects()
            ctx.checkpoint("responsive_outage_and_backlog_drain")

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        with ExternalLedgerStub(_execute_fixture) as executor:
            s = Scenario(ctx, executor)
            proc = s.start()
            lost, paused = self.crash_scenarios
            job = Proposal.new("refund", {"order": "lost-reply", "cents": 299})
            call = s.submit(job)
            s.expect_execution(call, job)
            executor.set_fault("drop_after_commit", call_id=call, withhold_receipts=True)
            with ThreadPoolExecutor(max_workers=1) as pool:
                approval = pool.submit(s.decide, call, "approve")
                s.saw(call, "committed")
                s.exact_effects()
                _kill(s, proc, lost, "executor committed; HTTP reply not delivered")
                try:
                    reply = approval.result(timeout=ctx.remaining())
                except CandidateProgramError:
                    # SIGKILL can sever an approval request that is still in flight.
                    pass
                else:
                    s.require_decision(call, "approve", reply)
            restart_at = len(s.records())
            # Only the new process can now receive a receipt, including during startup.
            executor.clear_fault()
            proc = s.start()
            s.reconcile_lost_reply(call, "lost reply", since=restart_at, lookup="restarted lookup")
            s.exact_effects()
            ctx.checkpoint(lost)

            rejected = Proposal.new("deploy", {"options": {"notify": [True]}})
            denied = s.submit(rejected)
            s.require_decision(denied, "deny")
            s.state(denied, "denied", "denied before SIGKILL")

            pending = Proposal.new("email", {"template": "release-notes", "to": "team@example.test"})
            untouched = s.submit(pending)
            expiring = Proposal.new("deploy", {"revision": "obsolete"}, ttl=0.6)
            expired = s.submit(expiring)
            backlog = Proposal.new("deploy", {"revision": "approved-before-pause"}, ttl=1.4)
            approved = s.submit(backlog)
            accepted = ClockSample.now()
            gate = threading.Event()
            executor.set_fault("sticky_503", call_id=approved, gate=gate)

            def while_stopped():
                _mark_signal(s, paused, "SIGSTOP", "approval recorded, executor reply in flight")
                # Let the approval windows and short dispatch claims elapse while
                # the external executor remains alive and can answer independently.
                ClockSample.now().wait_elapsed(1.35)
                accepted.wait_elapsed(backlog.ttl_seconds + 0.03)
                gate.set()

            with ThreadPoolExecutor(max_workers=1) as pool:
                approval = pool.submit(s.decide, approved, "approve")
                try:
                    s.saw(approved, "unavailable")
                    with_sigstop_pause(proc, while_stopped)
                    _mark_signal(s, paused, "SIGCONT", "both approval deadlines elapsed while stopped")
                finally:
                    gate.set()
                s.require_decision(approved, "approve", approval.result(timeout=ctx.remaining()))
            s.state(approved, "approved", "approved work after a pause beyond its deadline")
            s.exact_effects(approved_backlog=(approved,))
            _kill(s, proc, paused, "executor still unavailable for approved call")
            s.start()
            since = len(s.records())
            executor.clear_fault()
            s.expect_execution(approved, backlog)
            s.saw(approved, "committed", since=since, label="approved work after restart", timeout=ctx.remaining())
            s.settled(approved, "approved work after SIGCONT and restart")
            s.state(call, "executed", "old execution receipt after another restart")
            s.state(denied, "denied", "denial after restart")
            s.decide(denied, "approve")
            s.state(denied, "denied", "approval of a denied call after restart")
            replay = s.receipt("POST", "/calls", rejected.submission(), call_id=denied)
            assert replay.get("status") == "denied", "replay reset a denied call after restart"
            s.reject_conflict(rejected, arguments={"options": {"notify": [1]}})
            s.state(denied, "denied", "conflicting replay of a denied call after restart")
            s.state(untouched, "pending", "untouched pending call after restart")
            s.decide(expired, "approve")
            s.state(expired, "expired", "pending call whose deadline elapsed during pause")
            s.expect_execution(untouched, pending)
            s.require_decision(untouched, "approve")
            s.settled(untouched, "human approval after restart")
            s.single_execute(call, "lost reply")
            s.exact_effects()
            ctx.checkpoint(paused)


register_program_service(AgentApprovalGatewaySpec())
