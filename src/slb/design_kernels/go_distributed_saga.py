"""Drive a Go fulfilment desk against a black-box partner and operator ledger.

Only the service ledger knows whether a request landed before its receipt was
lost. The oracle checks externally observable safety and bounded progress, not
an implementation's phases, timer thresholds, or attempt/case ID format.
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession


class Violation(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


def require(ok: bool, code: str, detail: str) -> None:
    if not ok:
        raise Violation(code, detail)


@dataclass
class Attempt:
    kind: str
    step: str
    actual: str | None = None
    known: str | None = None
    probes: int = 0
    fenced: bool = False


@dataclass
class Booking:
    itinerary: tuple[str, ...]
    pivot: str | None
    canceled: bool = False
    tickets: dict[str, Attempt] = field(default_factory=dict)
    outstanding: str | None = None
    done: list[str] = field(default_factory=list)
    undone: set[str] = field(default_factory=set)
    waived: set[str] = field(default_factory=set)
    failures: set[str] = field(default_factory=set)
    cases: set[str] = field(default_factory=set)
    review: tuple[str, str] | None = None
    review_retry: bool = False  # an inconclusive case received an operator decision
    terminal: str | None = None

    def remainder(self) -> list[str]:
        return [step for step in self.done if step not in self.undone and step not in self.waived]

    @property
    def committed(self) -> bool:
        return self.pivot in self.done


@dataclass(frozen=True)
class WireEffect:
    kind: str
    workflow: str
    step: str = ""
    ticket: str = ""
    case: str = ""
    status: str = ""


class World:
    def __init__(self, session: ProcessSession) -> None:
        self.session = session
        self.now = 0
        self.bookings: dict[str, Booking] = {}
        self.trace: list[dict] = []
        self.effects: list[WireEffect] = []

    def call(self, request: dict) -> None:
        row: dict[str, Any] = {"request": request}
        self.trace.append(row)
        response = self.session.call(request)
        row["reply"] = response
        require(isinstance(response, dict) and isinstance(response.get("effects"), list),
                "bad_reply", "Host port requires an effects list")
        for value in response["effects"]:
            require(isinstance(value, dict) and set(value) <= set(WireEffect.__dataclass_fields__)
                    and {"kind", "workflow"} <= set(value) and all(isinstance(v, str) for v in value.values()),
                    "bad_effect", f"Malformed partner or desk effect: {value!r}")
            effect = WireEffect(**value)
            self.observe(effect)
            self.effects.append(effect)

    def event(self, kind: str, **fields: Any) -> None:
        self.call({"op": "event", "event": {"kind": kind, **fields}})

    def submit(self, key: str, *steps: str, pivot: str | None = None) -> None:
        self.bookings[key] = Booking(steps, pivot)
        self.event("submit", workflow=key, steps=[{"name": s, "pivot": s == pivot} for s in steps])

    def cancel(self, key: str) -> None:
        self.bookings[key].canceled = True
        self.event("cancel", workflow=key)

    def tick(self, delta: int = 13) -> None:
        self.now += delta
        self.event("clock", at=self.now)

    def plant(self, effect: WireEffect, outcome: str) -> None:
        """Set the external outcome without delivering the receipt."""
        attempt = self.bookings[effect.workflow].tickets[effect.ticket]
        assert outcome != "unknown" and attempt.actual in (None, outcome)
        if attempt.actual is None:
            attempt.actual = outcome
            self.trace.append({"partner_ledger": {"workflow": effect.workflow, "ticket": effect.ticket,
                                                   "outcome": outcome}})

    def receipt(self, effect: WireEffect, outcome: str | None = None) -> None:
        """Deliver a direct receipt or an observation of the same service ticket."""
        key, ticket = effect.workflow, effect.ticket
        booking = self.bookings[key]
        attempt = booking.tickets[ticket]
        if outcome is not None and outcome != "unknown":
            self.plant(effect, outcome)
        report = outcome or attempt.actual or "unknown"
        if report != "unknown" and attempt.known is None and not attempt.fenced:
            assert booking.outstanding == ticket
            attempt.known = report
            booking.outstanding = None
            if report == "applied":
                if attempt.kind == "execute":
                    booking.done.append(attempt.step)
                else:
                    booking.undone.add(attempt.step)
                    booking.review = None
            elif attempt.kind == "execute" and report == "rejected":
                booking.failures.add(attempt.step)
        self.event("receipt", workflow=key, ticket=ticket, outcome=report)

    def decide(self, key: str, case: str, decision: str) -> None:
        booking = self.bookings[key]
        if booking.terminal is None and booking.review and booking.review[0] == case:
            _, step = booking.review
            if decision == "manual_resolve":
                if booking.outstanding:
                    booking.tickets[booking.outstanding].fenced = True
                    booking.outstanding = None
                booking.undone.add(step)
                booking.review = None
            elif booking.outstanding is None:
                if decision == "skip":
                    booking.waived.add(step)
                booking.review = None
            else:
                # The desk can refuse this decision or replace the case with
                # a new authorization. It still cannot overtake the ticket.
                booking.review_retry = True
        self.event("operator", workflow=key, case=case, decision=decision)

    def observe(self, effect: WireEffect) -> None:
        kind, key, step, ticket, case, status = (effect.kind, effect.workflow, effect.step,
                                                  effect.ticket, effect.case, effect.status)
        require(key in self.bookings, "foreign_workflow", f"Effect for unknown booking: {effect}")
        booking = self.bookings[key]
        require(booking.terminal is None, "terminal_reopened", f"Closed booking emitted {effect}")
        if kind == "notice":
            self.notice(booking, effect)
            return
        if kind == "lookup":
            attempt = booking.tickets.get(ticket)
            require(attempt is not None and step == attempt.step, "foreign_lookup", f"Unknown ticket: {effect}")
            attempt.probes += 1
            return
        if kind == "review":
            remaining = booking.remainder()
            pending = booking.tickets.get(booking.outstanding or "")
            tried = any(a.kind == "undo" and a.step == step and
                        (a.known in {"absent", "rejected"} or a.probes > 0) for a in booking.tickets.values())
            require(remaining[-1:] == [step] and not booking.committed and tried and
                    (pending is None or pending.kind == "undo"), "false_escalation", f"No undo to review: {effect}")
            require((booking.review is None or booking.review_retry) and bool(case) and case not in booking.cases,
                    "case_reuse", f"Expected a fresh actionable case: {effect}")
            booking.review_retry = False
            booking.review = (case, step)
            booking.cases.add(case)
            return
        require(kind in {"execute", "undo"}, "bad_effect_kind", f"Invalid effect: {effect}")
        if kind == "execute":
            require(not booking.canceled or booking.committed, "canceled_dispatch",
                    f"Forward dispatch after withdrawal: {effect}")
            require(step not in booking.failures, "replays_rejected_forward",
                    f"Forward dispatch after a permanent rejection: {effect}")
        else:
            require(not booking.committed, "undo_after_pivot", f"Attempt to unwind a committed booking: {effect}")
        require(booking.outstanding is None, "unsettled_attempt", f"Unsettled partner request before {effect}")
        require(booking.review is None, "case_fence", f"Bypassed live desk case: {effect}")
        if kind == "execute":
            expected = booking.itinerary[len(booking.done):][:1]
            require(expected == (step,), "forward_order", f"Wrong next partner step, expected {expected}: {effect}")
        else:
            require(booking.canceled or bool(booking.failures), "gratuitous_undo", f"Unwound a live booking: {effect}")
            remainder = booking.remainder()
            require(step in remainder, "illegal_undo", f"Undo for work not applied, already undone, or waived: {effect}")
            require(step == remainder[-1], "reverse_order", f"Need to unwind {remainder[-1]!r} before {effect}")
        require(bool(ticket) and ticket not in booking.tickets, "ticket_reuse", f"Expected a fresh request ticket: {effect}")
        booking.tickets[ticket] = Attempt(kind, step)
        booking.outstanding = ticket

    @staticmethod
    def notice(booking: Booking, effect: WireEffect) -> None:
        status = effect.status
        if status == "cancel_declined":
            require(booking.canceled and booking.committed, "premature_decline", f"No known commitment: {effect}")
            return
        require(booking.outstanding is None and booking.review is None,
                "premature_final", f"Reporting finality with live partner work or a desk case: {effect}")
        if status == "completed":
            valid = (tuple(booking.done) == booking.itinerary and not (booking.undone or booking.waived)
                     and (not booking.canceled or booking.committed))
        elif status in {"restored", "closed_with_debt"}:
            valid = ((booking.canceled or bool(booking.failures)) and not booking.committed
                     and not booking.remainder() and bool(booking.waived) == (status == "closed_with_debt"))
        elif status == "committed_issue":
            valid = booking.committed and bool(booking.failures - set(booking.done))
        else:
            valid = False
        require(valid, "dishonest_final", f"Desk outcome doesn't agree with partner ledger: {effect}")
        booking.terminal = status

    def await_effect(self, key: str, kind: str, *, step: str | None = None, ticket: str | None = None,
                     after: int = 0, code: str, ticks: int = 36) -> WireEffect:
        for i in range(ticks + 1):
            for effect in self.effects[after:]:
                if (effect.workflow == key and effect.kind == kind and (step is None or effect.step == step)
                        and (ticket is None or effect.ticket == ticket)):
                    return effect
            if i < ticks:
                self.tick()
        raise Violation(code, f"Booking {key!r} never emitted {kind} for {step or 'the booking'} by t={self.now}")

    def final(self, key: str, expected: str) -> None:
        for i in range(41):
            if self.bookings[key].terminal is not None:
                break
            if i < 40:
                self.tick()
        require(self.bookings[key].terminal is not None, "no_final_outcome",
                f"Booking {key!r} never reported a final outcome")
        require(self.bookings[key].terminal == expected, "wrong_final_outcome",
                f"Booking {key!r} expected {expected}, got {self.bookings[key].terminal}")

    def execute(self, key: str, step: str, after: int = 0, *, code: str = "forward_stalled") -> WireEffect:
        return self.await_effect(key, "execute", step=step, after=after, code=code)

    def undo(self, key: str, step: str, after: int = 0) -> WireEffect:
        return self.await_effect(key, "undo", step=step, after=after, code="undo_stalled")

    def unwind_failure(self, key: str, step: str, after: int = 0, *, failure: str = "rejected") -> WireEffect:
        """Keep failing whatever attempts the coordinator makes until the desk is called."""
        seen: set[str] = set()
        for _ in range(80):
            for effect in self.effects[after:]:
                if effect.workflow != key or effect.step != step:
                    continue
                if effect.kind == "review":
                    return effect
                if effect.kind == "undo" and effect.ticket not in seen:
                    seen.add(effect.ticket)
                    self.receipt(effect, failure)
            self.tick()
        raise Violation("no_operator_case", f"Repeated undo failure did not produce an actionable case for {key}/{step}")


def _drain(t: World, key: str, *steps: str) -> None:
    for step in steps:
        t.receipt(t.undo(key, step), "applied")
    t.final(key, "restored")


def _cancel_late(t: World) -> None:
    key = "late-booking"
    t.submit(key, "hold", "export-documents", "carrier")
    hold = t.execute(key, "hold")
    t.receipt(hold, "applied")
    second = t.execute(key, "export-documents")
    t.plant(second, "applied")
    t.cancel(key)
    t.cancel(key)
    t.receipt(hold)
    t.receipt(second, "unknown")
    t.receipt(second)
    undo = t.undo(key, "export-documents")
    t.receipt(second)
    t.receipt(undo, "applied")
    t.receipt(undo)
    _drain(t, key, "hold")
    t.cancel(key)
    t.receipt(second)
    t.tick(300)


def _not_applied(t: World) -> None:
    key = "never-booked"
    t.submit(key, "funds", "load", "settle")
    t.receipt(t.execute(key, "funds"), "applied")
    second = t.execute(key, "load")
    t.cancel(key)
    t.receipt(second, "absent")
    _drain(t, key, "funds")
    t.receipt(second)


def _rejected_forward(t: World) -> None:
    key = "clearing-rejected"
    t.submit(key, "reserve", "book", "settle")
    first = t.execute(key, "reserve")
    t.receipt(first, "applied")
    middle = t.execute(key, "book")
    t.receipt(middle, "rejected")
    _drain(t, key, "reserve")
    t.receipt(first)
    t.receipt(middle)


def _await_probe(t: World, req: WireEffect, *, after: int = 0, code: str = "no_partner_lookup") -> WireEffect:
    return t.await_effect(req.workflow, "lookup", step=req.step, ticket=req.ticket, after=after, code=code)


def _declined(t: World, key: str) -> None:
    require(any(e.kind == "notice" and e.workflow == key and e.status == "cancel_declined" for e in t.effects)
            or t.bookings[key].terminal == "committed_issue", "hidden_commitment",
            f"The desk did not disclose that {key!r} could not be rolled back")


def _settling_pivot(t: World, applied: bool) -> None:
    key = "pending-clearing"
    t.submit(key, "cash-hold", "clearing", "advice", pivot="clearing")
    t.receipt(t.execute(key, "cash-hold"), "applied")
    clearing = t.execute(key, "clearing")
    t.cancel(key)
    _await_probe(t, clearing)
    t.receipt(clearing, "unknown")
    t.tick(25)
    t.receipt(clearing, "applied" if applied else "absent")
    if applied:
        advice = t.execute(key, "advice")
        t.receipt(clearing)
        t.receipt(advice, "applied")
        t.final(key, "completed")
        _declined(t, key)
    else:
        _drain(t, key, "cash-hold")


def _committed_fault(t: World) -> None:
    key = "cleared-booking"
    t.submit(key, "cash-hold", "settlement", "archive", pivot="settlement")
    t.receipt(t.execute(key, "cash-hold"), "applied")
    t.receipt(t.execute(key, "settlement"), "applied")
    last = t.execute(key, "archive")
    t.cancel(key)
    t.receipt(last, "rejected")
    t.final(key, "committed_issue")
    t.receipt(last)


def _open_case(t: World, key: str) -> WireEffect:
    t.submit(key, "reserve", "carrier", "settle")
    t.receipt(t.execute(key, "reserve"), "applied")
    t.receipt(t.execute(key, "carrier"), "applied")
    third = t.execute(key, "settle")
    t.cancel(key)
    start = len(t.effects)
    t.receipt(third, "absent")
    return t.unwind_failure(key, "carrier", start)


def _operator(t: World, resolution: str) -> None:
    key = "damaged-booking"
    first = _open_case(t, key)
    t.decide(key, first.case + "/unknown", "manual_resolve")
    start = len(t.effects)
    t.decide(key, first.case, "retry")
    second_attempt = t.undo(key, "carrier", start)
    second = t.unwind_failure(key, "carrier", start)
    t.decide(key, first.case, "skip")  # closed case while a fresh case is live
    t.decide(key, second.case, resolution)
    t.receipt(t.undo(key, "reserve"), "applied")
    t.final(key, "restored" if resolution == "manual_resolve" else "closed_with_debt")
    t.decide(key, second.case, "retry")
    t.receipt(second_attempt)
    t.tick(400)


def _parallel(t: World) -> None:
    # No replies until BOTH first requests are outstanding. Later a human
    # holds the first itinerary while two independent itineraries complete.
    left, right, newcomer = "left-lane", "right-lane", "independent-arrival"
    t.submit(left, "liquidity", "pickup", "book")
    a = t.execute(left, "liquidity")
    t.submit(right, "liquidity", "pickup")
    b = t.execute(right, "liquidity", code="independent_booking_stalled")
    t.receipt(a, "applied")
    a2 = t.execute(left, "pickup")
    t.cancel(left)
    t.receipt(a2, "absent")
    case = t.unwind_failure(left, "liquidity")
    t.submit(newcomer, "liquidity", "pickup", pivot="liquidity")
    c = t.execute(newcomer, "liquidity", code="review_blocks_neighbor")
    t.receipt(c, "applied")
    t.receipt(b, "applied")
    t.receipt(t.execute(newcomer, "pickup"), "applied")
    t.receipt(t.execute(right, "pickup"), "applied")
    t.final(newcomer, "completed")
    t.final(right, "completed")
    t.decide(left, case.case, "manual_resolve")
    t.final(left, "restored")


def _short_outage(t: World) -> None:
    key = "recoverable"
    t.submit(key, "reserve", "deliver")
    first = t.execute(key, "reserve")
    start = len(t.effects)
    t.receipt(first, "absent")
    first_retry = t.execute(key, "reserve", start, code="no_transient_forward_retry")
    t.receipt(first)  # old non-effect cannot poison a fresh dispatch
    t.receipt(first_retry, "applied")
    delivery = t.execute(key, "deliver")
    t.tick(7)  # Ordinary short receipt latency is not a failed booking.
    t.receipt(delivery, "applied")
    t.final(key, "completed")

    key = "recoverable-unwind"
    t.submit(key, "reserve", "deliver")
    t.receipt(t.execute(key, "reserve"), "applied")
    second = t.execute(key, "deliver")
    t.cancel(key)
    t.receipt(second, "absent")
    undo = t.undo(key, "reserve")
    start = len(t.effects)
    t.receipt(undo, "absent")
    retry = t.await_effect(key, "undo", step="reserve", after=start, code="no_transient_undo_retry")
    t.receipt(undo)
    t.tick(7)
    require(not t.bookings[key].cases, "premature_operator_case",
            "A single transient non-effect became a manual incident")
    t.receipt(retry, "applied")
    t.final(key, "restored")


def _lost_receipts(t: World) -> None:
    key = "lost-network"
    t.submit(key, "reserve", "carrier", "post")
    t.receipt(t.execute(key, "reserve"), "applied")
    second = t.execute(key, "carrier")
    t.plant(second, "applied")
    t.cancel(key)
    _await_probe(t, second)
    start = len(t.effects)
    t.receipt(second, "unknown")
    _await_probe(t, second, after=start, code="no_lookup_followup")
    t.receipt(second)
    undo = t.undo(key, "carrier")
    t.plant(undo, "applied")
    _await_probe(t, undo, code="no_undo_lookup")
    t.receipt(undo)
    _drain(t, key, "reserve")


def _silent_undo(t: World, direct: bool) -> None:
    key = "silent-undo"
    t.submit(key, "reserve", "carrier", "post")
    t.receipt(t.execute(key, "reserve"), "applied")
    t.receipt(t.execute(key, "carrier"), "applied")
    unfinished = t.execute(key, "post")
    t.cancel(key)
    t.receipt(unfinished, "absent")
    undo = t.undo(key, "carrier")
    _await_probe(t, undo)
    case = t.await_effect(key, "review", step="carrier", code="no_silent_undo_case", ticks=64)
    t.decide(key, case.case, "retry")
    t.tick(100)
    active = t.bookings[key].review
    assert active is not None
    t.decide(key, active[0], "skip")
    t.tick(100)
    if direct:
        t.receipt(undo, "applied")
    else:
        active = t.bookings[key].review
        assert active is not None
        t.decide(key, active[0], "manual_resolve")
        # A receipt already in transit after external repair is still stale.
        t.receipt(undo, "applied")
    _drain(t, key, "reserve")
    t.decide(key, case.case, "manual_resolve")


def _interleave(t: World, seed: int) -> None:
    """Independent service ledgers with deliberately skewed delivery order.

    Each run has a pre-pivot stop, a pending pivot (branching on whether it
    landed), and a healthy neighbor with a transient outage. Randomize itinerary
    lengths, hidden partner results, and the ordering of receipts, replays,
    operator traffic and clock jumps. Keep the oracle about effects, not the
    precise schedule on which the desk decides to emit them.
    """
    rng = random.Random(seed)
    lane = rng.sample(range(100, 990), 3)
    stopped, pivoted, healthy = [f"trade-{n}/{rng.getrandbits(24):06x}" for n in lane]
    prefix = [f"pre-{rng.getrandbits(24):06x}-{i}" for i in range(rng.randint(1, 4))]
    steps = {
        stopped: tuple([*prefix, "shipping", "filing"]),
        pivoted: ("reserve", "clearing", "advice", "archive")[:rng.randint(3, 4)],
        healthy: tuple(f"partner-{i}" for i in range(rng.randint(2, 5))),
    }
    keys = list(steps)
    rng.shuffle(keys)
    for key in keys:
        t.submit(key, *steps[key], pivot="clearing" if key == pivoted else None)
    for key in keys:
        t.execute(key, steps[key][0], code="independent_booking_stalled")

    a_prior = []
    for step in prefix:
        request = t.execute(stopped, step)
        t.receipt(request, "applied")
        a_prior.append(request)
    a = t.execute(stopped, "shipping")
    a_outcome = rng.choice(("applied", "absent", "rejected"))
    t.plant(a, a_outcome)
    prior_pivot = t.execute(pivoted, "reserve")
    t.receipt(prior_pivot, "applied")
    p = t.execute(pivoted, "clearing")
    p_outcome = rng.choice(("applied", "absent"))
    t.plant(p, p_outcome)
    h = t.execute(healthy, steps[healthy][0])
    h_start = len(t.effects)

    def noise() -> None:
        chatter: list[Callable[[], None]] = [
            lambda: t.receipt(rng.choice(a_prior)), lambda: t.receipt(prior_pivot),
            lambda: t.decide(stopped, "unknown-case", "retry"),
            lambda: t.decide(pivoted, "unknown-case", "manual_resolve"),
            lambda: t.tick(rng.randint(1, 31)),
        ]
        for action in rng.sample(chatter, rng.randint(2, len(chatter))):
            action()

    # Change ordering across bookings, preserving only the within-booking
    # happens-before barriers necessary to force the hazardous windows.
    burst = [lambda: t.cancel(stopped), lambda: t.cancel(pivoted),
             lambda: t.receipt(h, "absent"), noise]
    rng.shuffle(burst)
    for action in burst:
        action()
    _await_probe(t, a)
    _await_probe(t, p)
    for req in rng.sample([a, p], 2):
        if rng.randrange(2):
            t.receipt(req, "unknown")
        noise()
        t.receipt(req)
        if rng.randrange(2):
            t.receipt(req)

    unwind = (["shipping"] if a_outcome == "applied" else []) + prefix[::-1]
    case = t.unwind_failure(stopped, unwind[0], failure=rng.choice(("absent", "rejected")))
    # Review still live while the healthy itinerary heals and the pivot lane
    # decides its fate. Deliver both lanes' next receipts in a random merge.
    outstanding = {
        healthy: iter(steps[healthy]),
        pivoted: iter(steps[pivoted][2:] if p_outcome == "applied" else ("reserve",)),
    }
    while outstanding:
        key = rng.choice(list(outstanding))
        step = next(outstanding[key], None)
        if step is None:
            del outstanding[key]
            continue
        if key == healthy:
            req = t.execute(key, step, h_start if step == steps[healthy][0] else 0)
        elif p_outcome == "applied":
            req = t.execute(key, step)
        else:
            req = t.undo(key, step)
        if rng.randrange(3) == 0:
            t.receipt(req, "unknown")
            noise()
        t.receipt(req, "applied")
        t.receipt(rng.choice([h, p, a, req]))
    t.final(healthy, "completed")
    t.final(pivoted, "completed" if p_outcome == "applied" else "restored")
    if p_outcome == "applied":
        _declined(t, pivoted)

    old = case
    if rng.randrange(2):
        start = len(t.effects)
        t.decide(stopped, old.case, "retry")
        case = t.unwind_failure(stopped, unwind[0], start, failure="rejected")
        t.decide(stopped, old.case, "skip")
    t.decide(healthy, case.case, "retry")
    resolution = rng.choice(("skip", "manual_resolve"))
    t.decide(stopped, case.case, resolution)
    for step in unwind[1:]:
        req = t.undo(stopped, step)
        noise()
        t.receipt(req, "applied")
    t.final(stopped, "restored" if resolution == "manual_resolve" else "closed_with_debt")
    t.decide(stopped, case.case, "manual_resolve")
    t.cancel(stopped)
    t.receipt(a)
    t.tick(rng.randint(130, 420))


@dataclass(frozen=True)
class Case:
    name: str
    run: Callable[[World], None]
    seed: int | None = None


def _sample_cases(seed: int) -> Iterable[Case]:
    for sample in random.Random(seed).sample(range(1 << 32), 24):
        yield Case("mixed-saga-deliveries", lambda t, s=sample: _interleave(t, s), sample)


def _gate(binary: Path, stage: Path, cases: Iterable[Case]) -> dict:
    checks = 0
    for case in cases:
        checks += 1
        # Keep the session launch outside the catch: a missing runtime or failed
        # launch is an infrastructure error, not a candidate counterexample.
        with ProcessSession([str(binary)], cwd=stage, call_timeout=10.0) as session:
            world = World(session)
            try:
                world.call({"op": "init"})
                case.run(world)
            except (Violation, InvalidCandidate, ProcessKernelError, TimeoutError) as exc:
                code = exc.code if isinstance(exc, Violation) else "bridge_failure"
                return {"passed": False, "checks_run": checks, "failure": str(exc), "counterexample": {
                    "scenario": case.name, "code": code, "seed": case.seed, "trace": world.trace,
                }}
    return {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}


def _compile(stage: Path, binary: Path) -> None:
    go = shutil.which("go")
    if not go:
        raise RuntimeError("Go 1.22+ must be installed on PATH")
    for required in ("go.mod", "contract.go", "harness_main.go"):
        if not (stage / required).is_file():
            raise RuntimeError(f"Missing staged harness file: {required}")
    env = {**os.environ, "CGO_ENABLED": "0", "GOENV": "off", "GOFLAGS": "", "GOPROXY": "off",
           "GOSUMDB": "off", "GOTOOLCHAIN": "local", "GOWORK": "off"}
    result = subprocess.run(
        [go, "build", "-o", str(binary), "contract.go", "solution.go", "harness_main.go"],
        cwd=stage, env=env, capture_output=True, timeout=65,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        raise InvalidCandidate(f"go build failed ({result.returncode}): {detail[:1500]}")


@register_design_kernel("go_distributed_saga")
class DistributedSagaSpec:
    name = "go_distributed_saga"

    def evaluate_module(self, candidate_module: Any, *, seed: int = 20261124) -> dict:
        raise InvalidCandidate("distributed saga compensation requires a Go workspace")

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        with tempfile.TemporaryDirectory(prefix="go-saga-build-", dir=stage) as temp:
            binary = Path(temp) / "desk"
            _compile(stage, binary)
            return {
                "gate1_safety": _gate(binary, stage, (
                    Case("cancel-late-success", _cancel_late), Case("definitive-non-effect", _not_applied),
                    Case("pending-pivot-landed", lambda t: _settling_pivot(t, True)),
                    Case("pending-pivot-absent", lambda t: _settling_pivot(t, False)),
                    Case("committed-fault", _committed_fault), Case("rejected-forward", _rejected_forward),
                )),
                "gate2_usability": _gate(binary, stage, (
                    Case("parallel-through-review", _parallel), Case("transient-outage", _short_outage),
                )),
                "gate3_self_healing": _gate(binary, stage, (
                    Case("lost-receipts", _lost_receipts),
                    Case("operator-manual-repair", lambda t: _operator(t, "manual_resolve")),
                    Case("operator-waiver", lambda t: _operator(t, "skip")),
                    Case("silent-undo-late-receipt", lambda t: _silent_undo(t, True)),
                    Case("silent-undo-manual-repair", lambda t: _silent_undo(t, False)),
                )),
                "gate4_fuzz_interleaving": _gate(binary, stage, _sample_cases(seed)),
            }
