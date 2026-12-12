"""Replay physical-world stimuli; judge pages and the dashboard, not router internals.

Domain anchors: duplicate notifications after a resolve and refiring storms
reported in prometheus/alertmanager#4008 and #4405, and PagerDuty's on-call
escalation and acknowledgement timeouts. The harness is a virtual dispatcher,
not a specification of either product's internal lifecycle or timing policy.
"""

from __future__ import annotations

import inspect
import random
from collections import deque
from dataclasses import dataclass, field
from types import SimpleNamespace

from . import InvalidCandidate, register_design_kernel


_TIERS = ("primary", "secondary", "manager")
_PROMPTLY = (0.0, 0.25, 0.75, 1.0, 3.0, 10.0, 15.0)
# Give a range of human-scale policies room to act without using wall time.
_HORIZON = (1.0, 4.0) + (30.0,) * 4 + (300.0,) * 8 + (3600.0,) * 24


class _Violation(Exception):
    pass


def _require(ok, message):
    if not ok:
        raise _Violation(message)


@dataclass(frozen=True)
class _Snooze:
    action_id: str
    start: float
    requested: float


@dataclass(eq=False)
class _Occurrence:
    # Only facts from accepted external inputs and observed physical output.
    pair: tuple[str, str]
    key: str | None = None
    ack: bool = False
    owners: set[str] = field(default_factory=set)
    snooze: _Snooze | None = None
    ladder: list[tuple[str, float]] = field(default_factory=list)
    wakes: set[str] = field(default_factory=set)


class _Run:
    def __init__(self, contract, factory):
        self.contract = contract
        self.factory = factory
        self.time = 0.0
        self.ids = 0
        self.roster = {}
        self.active = {}
        self.seen_events = set()
        self.seen_actions = set()
        self.view = {}
        self.pending = deque()
        self.trace = deque(maxlen=48)
        self.fault = None

    def start(self):
        ports = SimpleNamespace(now=self.now, page=self.page, emit_incident_view=self.publish)
        self.router = self.call(self.factory, ports)

    def note(self, text):
        self.trace.append(f"{self.time:g} {text[:220]}")

    def check(self, ok, reason):
        # An attempted bad page remains a violation even if the router catches it.
        if not ok:
            self.fault = self.fault or reason
            raise _Violation(self.fault)

    def call(self, callback, *args):
        try:
            result = callback(*args)
        except _Violation:
            raise
        except BaseException as exc:
            if self.fault:
                raise _Violation(self.fault) from exc
            raise _Violation(f"{callback.__name__} raised {type(exc).__name__}: {str(exc)[:240]}") from exc
        _require(self.fault is None, self.fault)
        return result

    def now(self):
        return self.time

    def page(self, responder, incident_key, tier, reason):
        self.note(f"page {incident_key!r} {tier!r} to {responder!r}: {reason!r}")
        self.check(isinstance(incident_key, str) and incident_key, "page without an incident key")
        self.check(isinstance(tier, str) and tier.strip(), f"page at invalid tier {tier!r}")
        self.check(isinstance(responder, str) and responder, "page without a responder")
        self.check(isinstance(reason, str) and reason.strip(), "page without a reason")
        # A design may page before publishing its opaque key. Capture facts at
        # the moment of the page, not when the dashboard eventually binds it.
        candidates = [
            (
                ep,
                ep.ack,
                ep.snooze,
                frozenset(ep.owners),
                {t: self.roster[(ep.pair[0], t)] for t in _TIERS},
            )
            for ep in self.active.values() if ep.key is None or ep.key == incident_key
        ]
        self.check(candidates, f"page with no live incident (after resolution?): {incident_key!r}")
        self.pending.append((self.time, incident_key, tier, responder, candidates))
        self._read_pages()

    def _read_pages(self):
        while self.pending:
            time_s, key, tier, responder, candidates = self.pending[0]
            bound = next((row for row in candidates if row[0].key == key), None)
            if bound is None:
                if any(ep.key is None and self.active.get(ep.pair) is ep for ep, *_ in candidates):
                    return
                self.check(False, f"page with no live incident: {key!r}")
            ep, ack, snooze, owners, roster_now = bound
            self.pending.popleft()
            if ack:
                self.check(snooze is not None, f"escalation/page after ack for {ep.pair!r}")
                # Prompt explicitly allows notifying the current owner or current on-call
                # when snooze expires, without prescribing the tier label for a wake reminder.
                allowed_targets = set(owners) | (
                    {roster_now[tier]} if tier in _TIERS else set(roster_now.values())
                )
                self.check(
                    responder in allowed_targets,
                    f"invalid snooze wake recipient for {ep.pair!r}: {responder!r} not in {sorted(allowed_targets)!r}",
                )
                # Ordinary short requests should be honored. A very long request
                # may be capped by the candidate; we don't prescribe that cap.
                self.check(time_s > snooze.start and (
                    snooze.requested > 3.0 or time_s >= snooze.start + snooze.requested
                ), f"page before snooze expiry for {ep.pair!r}")
                self.check(snooze.action_id not in ep.wakes, f"duplicate page after snooze for {ep.pair!r}")
                ep.wakes.add(snooze.action_id)
            else:
                self.check(tier in _TIERS, f"page at unknown tier {tier!r}")
                on_call = roster_now[tier]
                self.check(responder == on_call, f"off-shift page for {ep.pair!r} at {tier}: {responder!r} != {on_call!r}")
                tiers = [name for name, _ in ep.ladder]
                self.check(tier not in tiers, f"duplicate page at {tier} for {ep.pair!r}")
                self.check(tier == _TIERS[len(tiers)], f"escalation tier out of order for {ep.pair!r}: {tier}")
                self.check(not ep.ladder or time_s > ep.ladder[-1][1],
                           f"no opportunity to acknowledge before {tier} page for {ep.pair!r}")
                ep.ladder.append((tier, time_s))

    def publish(self, incidents):
        self.check(isinstance(incidents, dict), "dashboard is not an incident dictionary")
        actual = {}
        pairs = set()
        for key, row in incidents.items():
            self.check(isinstance(key, str) and key and isinstance(row, dict), "invalid dashboard row")
            pair = (row.get("service"), row.get("fingerprint"))
            self.check(all(isinstance(part, str) for part in pair), "dashboard must identify service and fingerprint")
            self.check(pair in self.active, f"dashboard shows no live incident for {pair!r}")
            self.check(pair not in pairs, f"dashboard splits one live incident for {pair!r}")
            ep = self.active[pair]
            self.check(ep.key is None or ep.key == key, f"live incident key changed for {pair!r}")
            ep.key = key
            actual[key] = pair
            pairs.add(pair)
        if actual != self.view:
            self.note(f"dashboard {actual!r}")
        self.view = actual
        self._read_pages()

    def tick(self, dt=0.0):
        self.time += dt
        self.note("clock tick")
        self.call(self.router.on_clock_tick, self.time)

    def until(self, ready, why, steps=_PROMPTLY):
        for dt in steps:
            if ready():
                return
            self.tick(dt)
        _require(ready(), why)

    def settle(self):
        self.until(lambda: self.view == {ep.key: ep.pair for ep in self.active.values()},
                   f"dashboard did not converge to live incidents {list(self.active)!r}")
        _require(not self.pending, "page key was never published for a live incident")

    def wait_tier(self, ep, tier):
        initial = tier == "primary"
        message = (f"no primary page for {ep.pair!r}" if initial
                   else f"unacknowledged incident {ep.pair!r} never escalated to {tier}")
        self.until(lambda: any(t == tier for t, _ in ep.ladder), message,
                   _PROMPTLY if initial else _HORIZON)
        return ep.key

    def wait_wake(self, ep, action, *, capped=False):
        self.until(lambda: action.action_id in ep.wakes,
                   f"snoozed incident {ep.pair!r} never woke" + (" within a bounded duration" if capped else ""),
                   _HORIZON if capped else _PROMPTLY)

    def shift(self, service, tier, responder):
        self.note(f"shift {service!r} {tier} to {responder!r}")
        self.roster[service, tier] = responder
        self.call(self.router.on_shift_update, self.contract.ShiftUpdate(self.time, service, tier, responder))

    def shifts(self, *services, rotation="day"):
        for service in services:
            for tier in _TIERS:
                self.shift(service, tier, f"{service}/{rotation}/{tier}")

    def alert(self, service, fingerprint, kind="firing", severity="critical"):
        self.ids += 1
        event = self.contract.AlertSignal(self.time, f"event-{self.ids}", service, fingerprint, severity, kind)
        self.deliver_alert(event)
        return event

    def deliver_alert(self, event):
        # The replay retains the payload's original timestamp; virtual receipt
        # time comes from now(). Equal-time events still have a delivery order.
        pair = (event.service, event.fingerprint)
        replay = event.event_id in self.seen_events
        self.note(f"alert {event.event_id} {pair!r} {event.kind} {event.severity}" + (" replay" if replay else ""))
        if not replay:
            self.seen_events.add(event.event_id)
            if event.kind == "firing" and pair not in self.active:
                self.active[pair] = _Occurrence(pair)
            elif event.kind == "resolved":
                self.active.pop(pair, None)
        self.call(self.router.on_alert, event)
        self._read_pages()

    def incident(self, service, fingerprint):
        event = self.alert(service, fingerprint)
        ep = self.active[service, fingerprint]
        self.wait_tier(ep, "primary")
        return event, ep

    def action(self, ep, kind, *, tier="primary", seconds=0.0):
        self.ids += 1
        actor = self.roster[ep.pair[0], tier]
        action = self.contract.ResponderAction(self.time, f"action-{self.ids}", ep.key, actor, kind, seconds)
        self.deliver_action(ep, action)
        return action

    def deliver_action(self, ep, action):
        replay = action.action_id in self.seen_actions
        duration = f" for {action.snooze_seconds:g}s" if action.kind == "snooze" else ""
        self.note(f"action {action.action_id} {action.incident_key!r} {action.kind}{duration} by {action.responder!r}"
                  + (" replay" if replay else ""))
        if not replay:
            self.seen_actions.add(action.action_id)
            if self.active.get(ep.pair) is ep:
                if action.kind == "ack":
                    ep.ack = True
                    ep.owners.add(action.responder)
                elif action.kind == "snooze" and ep.ack:
                    ep.owners.add(action.responder)
                    ep.snooze = _Snooze(action.action_id, self.time, action.snooze_seconds)
                elif action.kind == "resolve":
                    del self.active[ep.pair]
        self.call(self.router.on_responder_action, action)
        self._read_pages()

    def quiet_ticks(self):
        for dt in (0.0, 60.0, 900.0, 7200.0, 86400.0):
            self.tick(dt)


def _storm(r):
    r.shifts("billing", "identity")
    event, ep = r.incident("billing", "processor-timeout")
    # Transport retries and distinct firings that happen to describe the same fault.
    distinct = event
    for i in range(256):
        r.deliver_alert(event)
        distinct = r.alert(*ep.pair, severity="warning" if i % 2 else "critical")
        if i == 127:
            # Open another service in the middle of the storm, not after it drains.
            _, other = r.incident("identity", ep.pair[1])
            r.action(other, "ack")
        if i % 23 == 0:
            r.tick()
    r.settle()
    r.alert(*ep.pair, "resolved")
    r.deliver_alert(event)
    r.deliver_alert(distinct)  # even a coalesced, non-opening signal was consumed
    r.quiet_ticks()
    r.settle()  # the unrelated acknowledged incident is still live
    r.action(other, "resolve")


def _ack_race(r):
    r.shifts("storage")
    _, ep = r.incident("storage", "write-errors")
    first = r.action(ep, "ack")
    r.action(ep, "ack", tier="secondary")
    r.deliver_action(ep, first)
    r.quiet_ticks()
    r.settle()
    resolved = r.action(ep, "resolve", tier="secondary")
    r.action(ep, "resolve")
    r.deliver_action(ep, resolved)
    r.quiet_ticks()


def _close_before_clock(r):
    r.shifts("dispatch")
    old, ep = r.incident("dispatch", "unavailable")
    # No tick while time advances. Resolution wins delivery at this instant;
    # any now-overdue paging opportunity must observe that closure.
    r.time += 7200.0
    r.alert(*ep.pair, "resolved")
    r.tick()
    r.deliver_alert(old)
    r.quiet_ticks()


def _reopen_before_clock(r):
    r.shifts("reporting")
    old, ep = r.incident("reporting", "queue-stall")
    r.time += 7200.0
    # The old escalation may be overdue, but any page due now must relate
    # to the new occurrence, not to the one just resolved. The design can
    # use either a new key or a stable key with independently fenced work.
    manual = r.action(ep, "resolve")
    r.deliver_alert(old)
    r.alert(*ep.pair)
    r.deliver_action(ep, manual)
    r.tick()
    new = r.active[ep.pair]
    r.wait_tier(new, "primary")
    r.action(new, "ack")
    r.quiet_ticks()


def _handoff(r):
    r.shifts("warehouse")
    _, ep = r.incident("warehouse", "consumer-lag")
    r.shifts("warehouse", rotation="night")
    r.wait_tier(ep, "secondary")
    r.shift("warehouse", "manager", "warehouse/overnight-manager")
    r.wait_tier(ep, "manager")
    r.action(ep, "resolve", tier="manager")


def _snooze_and_isolation(r):
    r.shifts("search", "checkout")
    _, sleeping = r.incident("search", "latency")
    _, sibling = r.incident("search", "availability")
    r.action(sleeping, "ack")
    nap = r.action(sleeping, "snooze", seconds=2.0)
    r.shifts("search", rotation="relief")
    # Same fingerprint in a different service is independent as well.
    _, other = r.incident("checkout", "latency")
    r.action(sibling, "resolve")
    r.settle()
    r.wait_wake(sleeping, nap)
    r.deliver_action(sleeping, nap)  # must not schedule another wake
    r.action(other, "ack")
    r.quiet_ticks()
    second_nap = r.action(sleeping, "snooze", seconds=3.0)
    r.wait_wake(sleeping, second_nap)


def _next_occurrence(r):
    r.shifts("cache")
    original, ep = r.incident("cache", "miss-surge")
    resolved = r.alert(*ep.pair, "resolved")
    r.settle()
    r.deliver_alert(original)
    r.settle()
    _, new = r.incident(*ep.pair)
    r.deliver_alert(resolved)  # must not close the newer occurrence
    r.action(new, "ack")
    r.quiet_ticks()


def _silence(r):
    r.shifts("streaming", "email")
    _, ep = r.incident("streaming", "ingestion-stopped")
    # Continuing reminders from monitoring are not progress by a responder.
    # A live storm must not keep pushing an escalation deadline into the future.
    _, sibling = r.incident("email", "ingestion-stopped")
    r.action(sibling, "ack")
    for dt in _HORIZON:
        if ep.ladder[-1][0] == "manager":
            break
        r.time += dt
        r.alert(*ep.pair)
        r.tick()
    _require(ep.ladder[-1][0] == "manager", f"unacknowledged incident {ep.pair!r} never escalated through the ladder")
    r.quiet_ticks()
    # Reaching manager does not close a still-firing incident.
    r.settle()
    r.alert(*ep.pair, "resolved")
    r.alert(*sibling.pair, "resolved")
    r.quiet_ticks()


def _snooze_cap(r):
    r.shifts("payments")
    _, ep = r.incident("payments", "provider-errors")
    r.action(ep, "ack")
    nap = r.action(ep, "snooze", seconds=10.0**9)
    r.tick()
    r.wait_wake(ep, nap, capped=True)
    r.action(ep, "snooze", seconds=2.0)
    r.action(ep, "resolve", tier="secondary")
    r.quiet_ticks()


def _interleave(r, seed):
    rng = random.Random(seed)
    services = [f"{name}-{rng.getrandbits(20):05x}" for name in ("ledger", "worker")]
    rng.shuffle(services)
    r.shifts(*services)
    common = f"timeouts-{rng.getrandbits(20):05x}"
    pairs = [(services[0], common), (services[1], common), (services[0], "saturation")]
    rng.shuffle(pairs)
    firsts = {pair: r.alert(*pair) for pair in pairs}
    episodes = {pair: r.active[pair] for pair in pairs}
    for _ in range(rng.randrange(12, 65)):
        pair = rng.choice(pairs)
        if rng.getrandbits(1):
            r.deliver_alert(firsts[pair])
        else:
            r.alert(*pair, severity=rng.choice(("critical", "warning", "info")))
        if rng.randrange(5) == 0:
            r.tick()
    for ep in episodes.values():
        r.wait_tier(ep, "primary")
    r.settle()
    victim, sleeper, followup = episodes.values()

    # Concurrent acks, then roster changes while the incident is snoozed.
    acker, rival = rng.sample(_TIERS, 2)
    ack = r.action(sleeper, "ack", tier=acker)
    r.action(sleeper, "ack", tier=rival)
    nap = r.action(sleeper, "snooze", tier=acker, seconds=rng.choice((1.0, 2.0, 3.0)))
    changes = [(svc, tier) for svc in services for tier in _TIERS]
    rng.shuffle(changes)
    r.time += rng.choice((0.0, 0.25, 0.5))
    for svc, tier in changes:
        r.shift(svc, tier, f"{svc}/relief/{tier}-{rng.randrange(10000)}")
        if rng.randrange(4) == 0:
            r.tick()
    r.deliver_action(sleeper, ack)

    # Alternate which side wins: the tick can deliver a legitimate escalation,
    # or closure can arrive first at an instant when timers would be overdue.
    if rng.getrandbits(1):
        r.wait_tier(victim, "secondary")
    else:
        r.time += rng.choice((61.0, 300.0, 7200.0))
    if rng.getrandbits(1):
        manual = r.action(victim, "resolve", tier=rng.choice(_TIERS))
        cleared = r.alert(*victim.pair, "resolved")
    else:
        cleared = r.alert(*victim.pair, "resolved")
        manual = r.action(victim, "resolve", tier=rng.choice(_TIERS))
    r.tick()
    r.wait_wake(sleeper, nap)
    r.deliver_action(sleeper, nap)
    r.wait_tier(followup, "secondary")
    if rng.getrandbits(1):
        r.wait_tier(followup, "manager")
    r.action(followup, "ack", tier=rng.choice(_TIERS))
    r.deliver_alert(firsts[victim.pair])
    r.settle()

    _, reopened = r.incident(*victim.pair)
    r.deliver_alert(cleared)
    r.deliver_action(victim, manual)
    r.action(reopened, "ack")
    # Leave the reopened and unaffected incidents on the dashboard through a
    # quiet period, then resolve them all without leaving any pending wakeup.
    r.quiet_ticks()
    r.settle()
    r.action(sleeper, "snooze", tier=rng.choice(_TIERS), seconds=3.0)
    for ep in (reopened, followup, sleeper):
        r.alert(*ep.pair, "resolved")
    r.quiet_ticks()


def _api(module):
    cls = getattr(module, "IncidentRouter", None)
    if not isinstance(cls, type):
        raise InvalidCandidate("solution.py must define IncidentRouter")
    methods = [(cls, (None,))]
    for name in ("on_alert", "on_responder_action", "on_shift_update", "on_clock_tick"):
        fn = getattr(cls, name, None)
        if not callable(fn) or inspect.iscoroutinefunction(fn):
            raise InvalidCandidate(f"missing synchronous callback {name}")
        descriptor = inspect.getattr_static(cls, name)
        args = (None,) if isinstance(descriptor, (staticmethod, classmethod)) else (None, None)
        methods.append((fn, args))
    for fn, args in methods:
        try:
            inspect.signature(fn).bind(*args)
        except (ValueError, TypeError) as exc:
            raise InvalidCandidate(f"invalid signature for {fn.__name__}: {exc}") from exc
    return cls


def _gate(contract, factory, cases):
    for count, (case, *args) in enumerate(cases, 1):
        r = _Run(contract, factory)
        try:
            r.start()
            case(r, *args)
            r.settle()
        except _Violation as exc:
            example = {"scenario": case.__name__.removeprefix("_"), "trace": list(r.trace)}
            if args:
                example["case_seed"] = args[0]
            return {"passed": False, "checks_run": count, "failure": str(exc)[:500], "counterexample": example}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("incident_escalation_router")
class IncidentEscalationRouterKernel:
    name = "incident_escalation_router"

    def evaluate_module(self, candidate_module, *, seed=20261124):
        import contract  # staged by the grader, not present during plugin discovery

        factory = _api(candidate_module)
        rng = random.Random(seed)
        groups = {
            "gate1_safety": [(_storm,), (_ack_race,), (_close_before_clock,), (_reopen_before_clock,)],
            "gate2_usability": [(_handoff,), (_snooze_and_isolation,), (_next_occurrence,)],
            "gate3_self_healing": [(_silence,), (_snooze_cap,)],
            "gate4_fuzz_interleaving": [(_interleave, rng.getrandbits(64)) for _ in range(20)],
        }
        return {gate: _gate(contract, factory, cases) for gate, cases in groups.items()}
