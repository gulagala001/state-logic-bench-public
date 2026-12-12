"""Black-box window/sink checks, grounded in Flink's idle-input handling.

https://issues.apache.org/jira/browse/FLINK-40504 (2026-08-28) reports an
input staying idle downstream when it resumes without a strictly larger
checkpoint, letting peers outrun its backlog.
This is a mechanism-design adapter, not a reproduction of Flink's API.
"""

from __future__ import annotations

import inspect
import random
from itertools import chain, repeat
from dataclasses import dataclass
from types import SimpleNamespace

from . import InvalidCandidate, register_design_kernel


class _Violation(Exception):
    pass


def _require(ok, detail):
    if not ok:
        raise _Violation(detail)


@dataclass(frozen=True)
class _Delivery:
    event: object
    start: int
    may_be_late: bool
    must_be_late: bool


class _World:
    """Observe certificates, delivery identity, and irreversible sink writes.

    A healthy input with insufficient evidence disproves safe closure. For
    deliberately silent inputs allow exclusion at any point in the silence
    probe; do not infer the controller's timeout or require it to expose state.
    Past evidence is an upper bound on what could have closed (a turn may defer
    an already justified publication), not a rule for when to close anything.
    """

    def __init__(self, contract, width):
        self.contract = contract
        self.width = width
        self.now = 0
        self.agent = None
        self.trace = []
        self.fault = None
        self.connected = set()
        self.heard = {}  # active physical inputs and their checkpoint evidence
        self.quiet = set()
        self.possible = None
        self.published_end = None
        self.deliveries = {}
        self.by_window = {}
        self.results = {}
        self.late = set()

    def ports(self):
        return SimpleNamespace(window_width_ms=self.width, now_ms=lambda: self.now,
                               emit_window_result=self.emit, emit_late_event=self.reject)

    def note(self, *entry):
        self.trace.append([self.now, *entry])

    def check(self, ok, detail):
        if not ok:
            self.fault = self.fault or detail
            raise _Violation(self.fault)

    def call(self, callback, *args):
        try:
            result = callback(*args)
        except _Violation:
            raise
        except BaseException as exc:
            name = getattr(callback, "__name__", type(callback).__name__)
            raise _Violation(f"{name} raised {type(exc).__name__}: {str(exc)[:180]}") from exc
        _require(self.fault is None, self.fault)
        return result

    def observe(self):
        healthy = [point for source, point in self.heard.items() if source not in self.quiet]
        available = [point for point in self.heard.values() if point is not None]
        if not available or None in healthy:
            return
        bound = min(healthy) if healthy else max(available)
        if self.possible is None or bound > self.possible:
            self.possible = bound

    def change(self, source, connected=True):
        self.note("connect" if connected else "disconnect", source)
        if connected:
            self.connected.add(source)
            self.heard.setdefault(source, None)
        else:
            self.connected.remove(source)
            self.heard.pop(source, None)
        self.quiet.discard(source)
        self.observe()
        self.call(self.agent.on_source_change, source, connected)

    def signal(self, source, point=None, *, idle=False):
        assert source in self.connected
        self.note("idle" if idle else "heartbeat", source, point)
        self.quiet.discard(source)
        if idle:
            self.heard.pop(source, None)
        else:
            previous = self.heard.setdefault(source, None)
            if point is not None and (previous is None or previous < point):
                self.heard[source] = point
        self.observe()
        self.call(self.agent.on_source_signal, self.contract.SourceSignal(source, point, idle))

    def data(self, source, event_id, time, value):
        assert source in self.connected
        self.note("data", source, event_id, time, value)
        key = (source, event_id)
        event = self.contract.Event(source, event_id, time, value)
        self.quiet.discard(source)
        self.heard.setdefault(source, None)
        if key not in self.deliveries:
            start = time // self.width * self.width
            end = start + self.width
            self.deliveries[key] = _Delivery(
                event, start,
                self.possible is not None and end <= self.possible,
                self.published_end is not None and end <= self.published_end,
            )
            self.by_window.setdefault(start, []).append(key)
        else:
            assert event == self.deliveries[key].event
        self.call(self.agent.on_event, event)
        return source, event_id, time, value

    def tick(self, elapsed=0):
        self.now += elapsed
        self.note("tick")
        self.observe()
        self.call(self.agent.on_clock_tick, self.now)

    def emit(self, start, count, total):
        self.note("result", start if type(start) is int else "<non-int>",
                  count if type(count) is int else "<non-int>", total if type(total) is int else "<non-int>")
        self.check(all(type(v) is int for v in (start, count, total)) and start % self.width == 0 and count > 0,
                   "malformed window result")
        self.check(start not in self.results, "emitted a sealed window again")
        end = start + self.width
        self.check(self.possible is not None and end <= self.possible,
                   "sealed a window ahead of supported event-time progress")
        rows = tuple(self.by_window.get(start, ()))
        self.check(bool(rows), "emitted a window without any deliveries")
        self.results[start] = count, total, rows
        if self.published_end is None or end > self.published_end:
            self.published_end = end

    def reject(self, event):
        self.check(type(event) is self.contract.Event, "late sink did not receive an original Event")
        self.check(type(event.source_id) is str and type(event.event_id) is str,
                   "malformed late event identity")
        key = (event.source_id, event.event_id)
        self.note("late", *key)
        self.check(key in self.deliveries and event == self.deliveries[key].event
                   and type(event.event_time_ms) is int and type(event.value) is int,
                   "late sink changed or invented a delivery")
        self.check(key not in self.late, "routed a redelivery to the late sink twice")
        self.check(self.deliveries[key].may_be_late, "routed a valid in-time delivery to the late sink")
        self.late.add(key)

    def await_output(self, observed, failure):
        # Accept reactors, batched ticks and a modest publication debounce.
        for step in (0, 0, 0, 1, 10, 100, 1_000, 10_000):
            if observed():
                return
            self.tick(step)
        _require(observed(), failure)

    def expect(self, start):
        self.await_output(lambda: start in self.results, f"ready window {start} never emitted")

    def expect_late(self, *keys):
        self.await_output(lambda: all(key in self.late for key in keys),
                          "a delivery to an already sealed interval was not routed late")

    def wait_out_silence(self, absent, keepalive, start):
        # Exercise a range of liveness horizons, with explicit life signs for
        # other readers. None of these heartbeats adds event-time progress.
        self.quiet.add(absent)
        steps = (1, 10, 100, 200, 500)
        for step in chain(steps, repeat(1_000, 300)):
            for source in keepalive:
                self.signal(source)
            self.tick(step)
            if start in self.results:
                return
        _require(False, f"silent source held a ready window indefinitely (window {start})")

    def settled(self):
        # Check conservation after both sinks have had a turn. A borderline
        # reading in the same batch as progress may legitimately go either way.
        self.tick()
        self.expect_late(*(key for key, row in self.deliveries.items() if row.must_be_late))
        for start, keys in self.by_window.items():
            self.await_output(lambda: start in self.results or all(key in self.late for key in keys),
                              f"ready window {start} never emitted")
        self.tick()
        self.tick(1)  # retries/reconciliation after settlement must not republish
        accepted = {start: [key for key in keys if key not in self.late]
                    for start, keys in self.by_window.items()}
        for start, keys in accepted.items():
            _require(not keys or start in self.results, f"ready window {start} never emitted")
        for start, (count, total, rows) in self.results.items():
            keys = accepted.get(start, [])
            _require(bool(keys), "emitted an empty window")
            _require(set(keys) <= set(rows), "closed an interval without accounting for a later delivery")
            expected = (len(keys), sum(self.deliveries[key].event.value for key in keys))
            _require((count, total) == expected,
                     f"window {start} lost, duplicated, or changed accepted readings: "
                     f"expected {expected}, got {(count, total)}")


def _slow_reader(w):
    d = w.width
    w.change("fast")
    w.change("slow")
    w.data("slow", "first", 2, 17)
    w.signal("fast", 4 * d)
    w.tick()                           # newly connected, without a checkpoint
    w.signal("slow", d - 1)             # a real checkpoint, but still short of the end
    w.tick()
    for elapsed in (3, 11, 40, 170):
        w.signal("slow")                # alive, not a progress update
        w.signal("fast")
        w.tick(elapsed)
    w.data("slow", "edge", d - 1, -6)
    w.signal("slow", d)
    w.expect(0)
    w.settled()


def _finality(w):
    d = w.width
    w.change("sensor")
    original = w.data("sensor", "original", 2 * d + 2, 11)
    w.signal("sensor", 3 * d)
    w.expect(2 * d)
    w.tick(7)
    w.signal("sensor", d)               # cannot roll back published results
    w.data(*original)
    w.data("sensor", "old", 3 * d - 1, 100)
    w.data("sensor", "empty-hole", d + 1, 200)
    w.data("sensor", "old", 3 * d - 1, 100)
    w.expect_late(("sensor", "old"), ("sensor", "empty-hole"))
    w.data("sensor", "boundary", 3 * d, -15)
    w.signal("sensor", 4 * d)
    w.expect(3 * d)
    w.settled()


def _clock_is_not_progress(w):
    d = w.width
    w.change("edge")
    w.data("edge", "earlier", 5 * d + 1, -4)
    w.data("edge", "future", 9 * d + 3, 10)
    w.signal("edge", 2 * d)
    w.signal("edge", idle=True)
    for elapsed in (500, 60_000, 600_000):
        w.tick(elapsed)
    w.change("edge", False)
    w.change("replacement")
    w.signal("replacement", 10 * d)
    w.settled()


def _unordered_readings(w):
    d = w.width
    w.change("west")
    w.change("east")
    w.data("west", "same-local-id", d + 9, 13)
    w.signal("west", 2 * d)             # east keeps both windows open
    w.data("east", "same-local-id", 5, 21)
    w.signal("east", 4)
    w.data("west", "buffered-by-network", 2, -21)
    w.data("west", "ties-are-distinct", 2, 0)
    w.data("west", "same-local-id", d + 9, 13)
    w.signal("east", d)
    w.expect(0)
    w.data("east", "next", d, -8)
    w.signal("east", 2 * d)
    w.expect(d)
    w.settled()


def _membership(w):
    d = w.width
    for source in ("hot", "explicit", "unplugged"):
        w.change(source)
    w.data("hot", "ready", d + 1, 7)
    w.signal("hot", 2 * d)
    w.signal("explicit", idle=True)
    w.tick()                           # unplugged remains a witness until removal
    w.change("unplugged", False)
    w.expect(d)
    w.settled()


def _resumed_checkpoint(w):
    d = w.width
    w.change("live")
    w.change("returning")
    w.signal("returning", 2)
    w.data("live", "initial", 7, 3)
    w.data("live", "open", d + 1, 4)
    w.signal("returning", idle=True)
    w.signal("live", d)
    w.expect(0)
    w.signal("returning", 2)             # same checkpoint must still resume participation
    w.signal("live", 2 * d)
    w.tick()
    w.data("returning", "backlog", d + 2, 5)
    w.signal("returning", 2 * d)
    w.expect(d)
    w.settled()


def _resumed_delivery(w, replay):
    d = w.width
    w.change("peer")
    w.change("backfill")
    original = w.data("backfill", "first", 2, 3)
    w.data("peer", "open", d + 4, 5)
    w.signal("backfill", 3 * d)         # old, pre-idle progress cannot certify the backlog
    w.signal("backfill", idle=True)
    w.signal("peer", d)
    w.expect(0)
    if replay:
        w.data(*original)               # rejoin even though no new row is accepted
    else:
        w.data("backfill", "first-on-return", 3, 90)   # rejoin even though first row is late
    w.signal("peer", 2 * d)
    w.tick()
    w.data("backfill", "usable-backlog", d + 2, 7)
    w.signal("backfill", 2 * d)
    w.expect(d)
    w.settled()


def _silence_and_reconnect(w):
    d = w.width
    w.change("logger")
    w.change("remote")
    original = w.data("remote", "before-outage", 3, 2)
    w.data("logger", "waiting", d + 6, 7)
    w.signal("remote", d)
    w.signal("logger", 2 * d)
    w.expect(0)
    w.wait_out_silence("remote", ("logger",), d)
    w.change("remote", False)
    w.change("remote")
    w.signal("logger", 3 * d)
    w.data("logger", "fresh", 2 * d + 1, -4)
    w.tick()
    w.data(*original)
    w.data("remote", "outage-backlog", 2 * d + 2, 9)
    w.signal("remote", 3 * d)
    w.expect(2 * d)
    w.settled()


def _interleave(w, seed):
    rng = random.Random(seed)
    d = w.width
    base = rng.randint(-80, 80) * d
    end = base + d
    later = base + rng.randint(2, 7) * d
    frontier = later + d
    tail = frontier + rng.randint(2, 5) * d
    sources = [f"partition-{rng.getrandbits(48):012x}" for _ in range(rng.randint(3, 5))]
    slow, *peers = sources
    order = sources[:]
    rng.shuffle(order)
    for source in order:
        w.change(source)

    def batch(actions):
        rng.shuffle(actions)
        for callback, args in actions:
            callback(*args)
            if rng.randrange(3) == 0:
                w.tick(rng.randrange(4))

    def value():
        return rng.randint(-100, 100)

    original = (slow, "shared-offset", base + rng.randrange(d), value())
    rows = [original, original, (peers[0], "shared-offset", base + 1, value())]
    rows += [(rng.choice(sources), f"warm-{idx}",
              rng.choice((base, later, tail)) + rng.randrange(d), value()) for idx in range(rng.randint(7, 16))]
    # Guarantee an open target during reactivation and a nonempty sparse tail.
    rows += [(peers[-1], "target", later, value()), (peers[0], "tail", tail, value())]
    batch([(w.data, row) for row in rows] + [(w.signal, (source, base + 1)) for source in sources])
    batch([(w.signal, (source, end)) for source in peers])
    w.tick()
    outage = rng.choice(("idle", "disconnect", "silence"))
    if outage == "disconnect":
        w.change(slow, False)
    elif outage == "idle":
        w.signal(slow, idle=True)
    else:
        w.wait_out_silence(slow, peers, base)
        # By now only the peers could justify that publication. New activity
        # from slow starts with no usable proof beyond its old low report.
    w.expect(base)
    if outage == "disconnect":
        w.change(slow)
    wake = rng.randrange(3)
    if wake == 0:
        w.signal(slow, base + 1)
    elif wake == 1:
        w.data(*original)
    else:
        w.data(slow, "old-on-return", end - 1, value())
    extra = (slow, "valid-backlog", later + rng.randrange(d), value())
    batch([(w.signal, (source, frontier)) for source in peers] + [(w.data, extra), (w.data, extra)])
    if rng.getrandbits(1):
        w.tick()
    w.signal(slow, frontier)
    # Race an input against closure within a single delivery batch. It can
    # count or go late, but must not vanish, count twice, or hit both sinks.
    w.data(rng.choice(sources), "closure-race", frontier - 1, value())
    w.expect(later)
    w.data(peers[0], "old-empty-gap", end, value())
    batch([(w.signal, (source, tail + d)) for source in sources])
    w.expect(tail)
    w.settled()


def _entry_point(module):
    factory = getattr(module, "WindowController", None)
    if not isinstance(factory, type):
        raise InvalidCandidate("solution.py must define WindowController")
    callbacks = {"on_source_change": 2, "on_source_signal": 1, "on_event": 1, "on_clock_tick": 1}
    signatures = [(factory, (None,))]
    for name, arity in callbacks.items():
        callback = getattr(factory, name, None)
        if not callable(callback) or inspect.iscoroutinefunction(callback) or inspect.isasyncgenfunction(callback):
            raise InvalidCandidate(f"missing synchronous callback {name}")
        static = isinstance(inspect.getattr_static(factory, name), (staticmethod, classmethod))
        signatures.append((callback, (None,) * (arity + (not static))))
    for callback, args in signatures:
        try:
            inspect.signature(callback).bind(*args)
        except (TypeError, ValueError) as exc:
            raise InvalidCandidate(f"invalid signature for {callback.__name__}: {exc}") from exc
    return factory


def _gate(contract, factory, cases):
    for index, (name, width, case, args) in enumerate(cases, 1):
        world = _World(contract, width)
        try:
            world.note("start", width)
            world.agent = world.call(factory, world.ports())
            case(world, *args)
        except _Violation as exc:
            example = {"scenario": name, "window_width_ms": width, "trace": world.trace}
            if case is _interleave:
                example["case_seed"] = args[0]
            return {"passed": False, "checks_run": index, "failure": str(exc)[:500], "counterexample": example}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("event_time_watermark_windows")
class EventTimeWatermarkWindowsKernel:
    name = "event_time_watermark_windows"

    def evaluate_module(self, candidate_module, *, seed=20261124):
        import contract  # staged public inputs, not part of plugin discovery

        factory = _entry_point(candidate_module)
        rng = random.Random(seed)
        cases = {
            "gate1_safety": [
                ("healthy-slow-reader", 1_000, _slow_reader, ()),
                ("finality-and-empty-intervals", 220, _finality, ()),
                ("arrival-clock-is-not-event-time", 2_750, _clock_is_not_progress, ()),
            ],
            "gate2_usability": [
                ("distinct-out-of-order-readings", 400, _unordered_readings, ()),
                ("explicit-idleness-and-removal", 900, _membership, ()),
            ],
            "gate3_self_healing": [
                ("reactivate-at-unchanged-checkpoint", 800, _resumed_checkpoint, ()),
                ("reactivate-on-retry", 940, _resumed_delivery, (True,)),
                ("reactivate-on-late-delivery", 417, _resumed_delivery, (False,)),
                ("silent-source-then-reconnect", 640, _silence_and_reconnect, ()),
            ],
            "gate4_fuzz_interleaving": [
                (f"interleaving-{index:02d}", rng.randint(50, 5_000), _interleave, (rng.getrandbits(64),))
                for index in range(1, 21)
            ],
        }
        return {name: _gate(contract, factory, group) for name, group in cases.items()}
