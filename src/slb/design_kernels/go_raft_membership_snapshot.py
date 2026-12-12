"""Black-box tests for a physically separated, resizable Go registry.

Packet bodies are opaque: the network only schedules, drops and replays exact
wire envelopes. The oracle checks client histories and applied views, not a
model of any particular election, log, snapshot, or membership algorithm.
"""

from __future__ import annotations

import heapq
import random
import tempfile
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels._go_build import _compile_go
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession


_TICK = 25
_HOSTS = ("a", "b", "c", "d", "e")


class Counterexample(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def _expect(condition: bool, code: str, detail: str) -> None:
    if not condition:
        raise Counterexample(code, detail)


def _byte_size(body: str | None) -> int:
    # The harness uses Go's JSON representation of []byte. No decoding.
    if not body:
        return 0
    return len(body) // 4 * 3 - (2 if body.endswith("==") else int(body.endswith("=")))


def _brief(value: Any) -> Any:
    if isinstance(value, str) and len(value) > 100:
        return f"{value[:40]}…[{len(value)} chars]"
    return value


@dataclass
class Call:
    rid: str
    node: str
    op: str
    key: str
    value: str
    members: tuple[str, ...]
    start: int
    end: int | None = None
    ok: bool = False
    answer: str | None = None
    applied: int | None = None


@dataclass(frozen=True)
class Packet:
    source: str
    target: str
    data: str | None

    def event(self) -> dict:
        return {"from": self.source, "to": self.target, "data": self.data}


def _linearizable(calls: list[Call], order: set[tuple[str, str]]) -> bool:
    """Check a register without guessing which concurrent write won.

    `calls` contains successful calls and only those unconfirmed writes that
    somebody actually observed. Other unconfirmed writes can be omitted. A
    view gives an upper bound on a write's application time and ordering edges
    between successive versions at that host, but is not itself a quorum read.
    """
    writes = {c.value: i for i, c in enumerate(calls) if c.op == "write"}
    ends = [min(e for e in (c.end if c.ok else None, c.applied, float("inf")) if e is not None)
            for c in calls]
    edges: dict[int, list[int]] = defaultdict(list)
    for old, new in order:
        edges[writes[new]].append(writes[old])
    preds = [sum(1 << j for j, end in enumerate(ends) if end < c.start)
             | sum(1 << j for j in edges[i]) for i, c in enumerate(calls)]
    full = (1 << len(calls)) - 1

    @lru_cache(maxsize=None)
    def search(done: int, current: str | None) -> bool:
        if done == full:
            return True
        pending = full ^ done
        while pending:
            bit = pending & -pending
            pending ^= bit
            i = bit.bit_length() - 1
            if preds[i] & ~done:
                continue
            c = calls[i]
            if c.op == "read":
                if c.answer == current:
                    # Moving an enabled matching read earlier cannot change
                    # the register or prevent another operation from running.
                    return search(done | bit, current)
            elif search(done | bit, c.value):
                return True
        return False

    return search(0, None)


class Trial:
    def __init__(self, binary: Path, stage: Path, seed: int, initial: tuple[str, ...],
                 hosts: tuple[str, ...]) -> None:
        self.binary, self.stage = binary, stage
        self.seed, self.rng = seed, random.Random(seed)
        self.initial, self.hosts = initial, hosts
        self.live: dict[str, ProcessSession] = {}
        self.disk: dict[str, str] = {}
        self.views: dict[str, tuple[frozenset[str], dict[str, str]]] = {}
        self.calls: dict[str, Call] = {}
        self.writes: dict[tuple[str, str], Call] = {}
        self.view_order: dict[str, set[tuple[str, str]]] = defaultdict(set)
        self.archive: deque[Packet] = deque(maxlen=384)
        self.capture: list[Packet] | None = None
        self.blocked: set[tuple[str, str]] = set()
        self.queue: list[tuple[int, int, bool, Packet]] = []
        self.net_sequence = self.sequence = self.now = 0
        self.loss = self.dup = 0.0
        self.trace: deque[dict] = deque(maxlen=70)
        self.counts: Counter[str] = Counter()
        self.phase = "boot"

    def __enter__(self) -> Trial:
        return self

    def __exit__(self, *_exc: object) -> None:
        for session in self.live.values():
            session.close()
        self.live.clear()

    def record(self, kind: str, **details: Any) -> None:
        self.trace.append({"ms": self.now, "kind": kind, **details})

    def mark(self, phase: str) -> None:
        self.phase = phase
        self.record("phase", name=phase)

    def rpc(self, node: str, message: dict) -> dict:
        self.counts["bridge_calls"] += 1
        try:
            reply = self.live[node].call(message)
        except (InvalidCandidate, ProcessKernelError, TimeoutError) as exc:
            event = message.get("event", {})
            action = "clock"
            if client := event.get("client"):
                action = f"client:{client['id']}:{client['op']}"
            elif packet := event.get("packet"):
                action = f"packet:{packet['from']}→{packet['to']}"
            raise Counterexample("NODE_BRIDGE", f"{node} {message['op']}/{action}: {exc}") from exc
        _expect(reply.get("ok") is True, "NODE_BRIDGE", f"{node} did not acknowledge {message['op']}")
        return reply

    def start(self, *nodes: str) -> None:
        for node in nodes:
            if node in self.live:
                continue
            self.record("start", node=node, disk_bytes=self.disk_size(node))
            self.live[node] = ProcessSession([str(self.binary)], cwd=self.stage, call_timeout=5.0).__enter__()
            self.rpc(node, {"op": "init", "config": {"id": node, "initial": list(self.initial)},
                            "disk": self.disk.get(node)})

    def crash(self, *nodes: str) -> None:
        for node in nodes:
            if session := self.live.pop(node, None):
                self.record("crash", node=node, disk_bytes=self.disk_size(node))
                session.close()

    def disk_size(self, node: str) -> int:
        return _byte_size(self.disk.get(node))

    def cut(self, group: Iterable[str], *, direction: str = "both") -> None:
        side = frozenset(group)
        across = {(a, b) for a in side for b in self.hosts if b not in side}
        self.blocked = ((across if direction != "in" else set()) |
                        ({(b, a) for a, b in across} if direction != "out" else set()))
        self.record("partition", group=sorted(side), direction=direction)

    def heal(self) -> None:
        self.blocked.clear()
        self.record("heal")

    def _enqueue(self, packet: Packet, *, replay: bool = False) -> None:
        self.net_sequence += 1
        # A hop cannot recursively deliver another hop in the same batch.
        arrival = self.now + _TICK * self.rng.randint(1, 2)
        heapq.heappush(self.queue, (arrival, self.net_sequence, replay, packet))

    def replay(self, packets: Iterable[Packet]) -> None:
        batch = list(packets)
        if batch:
            self.record("replay", packets=len(batch), edges=sorted({f"{p.source}→{p.target}" for p in batch}))
        for packet in batch:
            # This is a previously emitted frame, not live communication
            # through a cut. It can still land after the link has gone down.
            self._enqueue(packet, replay=True)

    def _send(self, node: str, raw: Any) -> None:
        _expect(isinstance(raw, dict), "BAD_PACKET", f"{node} emitted a non-object packet")
        source, target, data = raw.get("from"), raw.get("to"), raw.get("data")
        _expect(source in (node, "") and isinstance(target, str) and bool(target)
                and (data is None or isinstance(data, str)), "BAD_PACKET", f"invalid packet envelope from {node}")
        packet = Packet(node, target, data)
        self.counts["sent"] += 1
        self.archive.append(packet)
        if self.capture is not None:
            self.capture.append(packet)
        if target not in self.live or (node, target) in self.blocked or self.rng.random() < self.loss:
            self.counts["dropped"] += 1
            return
        self._enqueue(packet)
        if self.rng.random() < self.dup:
            self._enqueue(packet)
            self.counts["duplicated"] += 1

    def _result(self, node: str, raw: Any) -> None:
        _expect(isinstance(raw, dict), "BAD_RESULT", f"{node} emitted a non-object result")
        rid, ok = raw.get("id"), raw.get("ok")
        call = self.calls.get(rid) if isinstance(rid, str) else None
        _expect(call is not None and call.node == node and call.end is None and type(ok) is bool,
                "BAD_RESULT", f"{node} returned unknown, misrouted, duplicate or invalid result {_brief(rid)!r}")
        call.end, call.ok = self.sequence, ok
        if ok and call.op == "read":
            found, value = raw.get("found"), raw.get("value")
            _expect(type(found) is bool and isinstance(value, str), "BAD_RESULT", f"bad read result {rid}")
            call.answer = value if found else None
            _expect(not found or (call.key, value) in self.writes, "UNKNOWN_READ_VALUE",
                    f"{node} read an unwritten value {_brief(value)!r} for {call.key!r}")
        self.record("result", node=node, id=rid, ok=ok, answer=_brief(call.answer))

    def _view(self, node: str, raw: Any) -> None:
        _expect(isinstance(raw, dict), "BAD_VIEW", f"{node} did not expose a View")
        roster, data = raw.get("members"), raw.get("values")
        roster = [] if roster is None else roster
        data = {} if data is None else data
        _expect(isinstance(roster, list) and all(isinstance(m, str) for m in roster)
                and isinstance(data, dict) and all(isinstance(v, str) for v in data.values()),
                "BAD_VIEW", f"{node} produced an invalid View")
        previous_roster, previous = self.views.get(node, (frozenset(), {}))
        _expect(previous.keys() <= data.keys(), "APPLIED_ROLLBACK",
                f"{node} lost applied keys {sorted(previous.keys() - data.keys())}")
        if data != previous or frozenset(roster) != previous_roster:
            changed = {}
            for key, value in data.items():
                old = previous.get(key)
                if old != value:
                    write = self.writes.get((key, value))
                    _expect(write is not None, "UNKNOWN_APPLIED_VALUE",
                            f"{node} applied unwritten value {_brief(value)!r} for {key!r}")
                    if write.applied is None:
                        write.applied = self.sequence
                    if old is not None:
                        before = self.writes[key, old]
                        _expect(write.applied >= before.start and not (
                            write.end is not None and write.ok and write.end < before.start),
                            "APPLIED_ROLLBACK", f"{node} moved {key!r} back from {before.rid} to {write.rid}")
                        _expect((value, old) not in self.view_order[key], "APPLIED_ROLLBACK",
                                f"{node} reversed applied versions for {key!r}: {before.rid} to {write.rid}")
                        self.view_order[key].add((old, value))
                    changed[key] = _brief(value)
            self.record("view", node=node, members=sorted(set(roster)), changed=changed)
        self.views[node] = frozenset(roster), data

    def step(self, node: str, *, client: dict | None = None, packet: Packet | None = None) -> None:
        self.sequence += 1
        response = self.rpc(node, {"op": "step", "event": {
            "now": self.now, "client": client, "packet": packet.event() if packet is not None else None,
        }})
        effects = response.get("effects")
        _expect(isinstance(effects, dict), "BAD_EFFECTS", f"{node} did not emit Effects")
        if (disk := effects.get("disk")) is not None:
            _expect(isinstance(disk, str), "BAD_DISK", f"{node} emitted a non-byte durable image")
            self.disk[node] = disk
        for field, consume in (("packets", self._send), ("results", self._result)):
            entries = effects.get(field)
            _expect(entries is None or isinstance(entries, list), "BAD_EFFECTS", f"{node} emitted invalid {field}")
            for entry in entries or ():
                consume(node, entry)
        self._view(node, effects.get("view"))

    def tick(self) -> None:
        self.now += _TICK
        ready = []
        while self.queue and self.queue[0][0] <= self.now:
            ready.append(heapq.heappop(self.queue))
        # Reordering at a common delivery time is independent of sender order.
        self.rng.shuffle(ready)
        for _, _, replay, packet in ready:
            if packet.target not in self.live or (not replay and (packet.source, packet.target) in self.blocked):
                self.counts["dropped"] += 1
                continue
            self.counts["replayed" if replay else "delivered"] += 1
            self.step(packet.target, packet=packet)
        for node in self.hosts:
            if node in self.live:
                self.step(node)

    def until(self, predicate: Callable[[], bool], deadline: int) -> bool:
        end = self.now + deadline
        while not predicate() and self.now < end:
            self.tick()
        return predicate()

    def advance(self, milliseconds: int) -> None:
        self.until(lambda: False, milliseconds)

    def issue(self, node: str, op: str, *, key: str = "", value: str = "",
              members: tuple[str, ...] = (), exact: bool = False) -> Call:
        rid = f"r{len(self.calls) + 1:04d}"
        if op == "write" and not exact:
            value = f"{value}|{rid}"
        c = Call(rid, node, op, key, value, members, self.sequence + 1)
        self.calls[rid] = c
        if op == "write":
            assert (key, value) not in self.writes
            self.writes[key, value] = c
        self.record("call", node=node, id=rid, op=op, key=key, value=_brief(value), members=list(members))
        self.step(node, client={"id": rid, "op": op, "key": key, "value": value, "members": list(members)})
        return c

    def progress(self, op: str, nodes: Iterable[str], *, code: str, key: str = "", value: str = "",
                 members: tuple[str, ...] = (), preferred: str | None = None, deadline: int = 4500) -> Call:
        """Try physical destinations, not guessed roles or redirect formats."""
        routes = tuple(dict.fromkeys(([preferred] if preferred else []) + list(nodes)))
        routes = tuple(n for n in routes if n in self.live)
        assert routes
        end = self.now + deadline
        calls: list[Call] = []
        while self.now < end:
            c = self.issue(routes[len(calls) % len(routes)], op, key=key, value=value, members=members)
            calls.append(c)
            # Avoid staging concurrent retries unnecessarily, especially for
            # slow but healthy config changes. Check all earlier invocations.
            delay = 650 if op == "resize" else 225
            if self.until(lambda: any(x.ok for x in calls) or c.end is not None, min(delay, end - self.now)):
                for x in calls:
                    if x.ok:
                        return x
            self.tick()
            for x in calls:
                if x.ok:
                    return x
        raise Counterexample(code, f"no successful {op} on {list(routes)} within {deadline} virtual ms")

    def stable(self, members: tuple[str, ...], expected: dict[str, str] | None = None, *,
               nodes: Iterable[str] | None = None, code: str, deadline: int = 4000) -> dict[str, str]:
        participants = tuple(members if nodes is None else nodes)
        wanted = frozenset(members)

        def settled() -> bool:
            views = [self.views.get(n) for n in participants]
            if any(v is None or v[0] != wanted for v in views):
                return False
            first = views[0][1]
            return all(v[1] == first for v in views) and (expected is None or first == expected)

        _expect(self.until(settled, deadline), code,
                f"{list(participants)} did not converge to {sorted(wanted)} with "
                + (f"values { {k: _brief(v) for k, v in expected.items()} }" if expected is not None else "equal views"))
        return dict(self.views[participants[0]][1])

    def history(self) -> None:
        by_key: dict[str, list[Call]] = defaultdict(list)
        seen: dict[str, set[str]] = defaultdict(set)
        for c in self.calls.values():
            if c.op == "read" and c.ok and c.answer is not None:
                seen[c.key].add(c.answer)
        for c in self.calls.values():
            if c.op != "resize" and (c.ok or (c.op == "write" and (c.applied is not None or c.value in seen[c.key]))):
                by_key[c.key].append(c)
        for key, calls in by_key.items():
            _expect(_linearizable(calls, self.view_order[key]), "NONLINEARIZABLE_REGISTER",
                    f"no real-time order for {key!r}; relevant calls: "
                    + ", ".join(f"{c.rid}:{c.op}@{c.start}-{c.end}="
                                f"{_brief(c.answer if c.op == 'read' else c.value)!r}" for c in calls[-16:]))

    def context(self) -> dict:
        return {"phase": self.phase, "virtual_ms": self.now, "live": sorted(self.live),
                "initial": list(self.initial), "hosts": list(self.hosts), "network": dict(self.counts),
                "disk_bytes": {n: self.disk_size(n) for n in self.hosts},
                "views": {n: {"members": sorted(m), "values": {k: _brief(v) for k, v in data.items()}}
                          for n, (m, data) in self.views.items()}, "trace": list(self.trace)}


def _assert_success_value(call: Call, value: str | None) -> None:
    _expect(call.answer == value, "READ_WRONG_VALUE",
            f"{call.rid} read {_brief(call.answer)!r}, expected {_brief(value)!r} for {call.key!r}")


def _stale_leader_replay(t: Trial) -> None:
    voters = t.initial
    t.start(*t.hosts)
    old = t.progress("write", voters, code="BOOT_UNAVAILABLE", key="routing", value="original")
    t.stable(voters, {"routing": old.value}, code="BOOT_DIVERGENCE")
    # Keep actual traffic from a functioning leader and its voters, not
    # synthesized votes or acknowledgements for a known wire protocol.
    t.advance(275)
    old_wire = [p for p in t.archive if old.node in (p.source, p.target)][-48:]
    t.mark("old-quorum-split-from-proposed-quorum")
    proposed = (old.node, *(n for n in t.hosts if n not in voters))
    t.cut(proposed)
    # All of the proposed voters are mutually reachable, but they cannot
    # authorize this resize without the previous voting majority. Submit it
    # before any operation that might independently stall the transition.
    resize = t.issue(old.node, "resize", members=proposed)
    # A request that does not overlap any fresh successful commit could
    # legitimately use a still-valid read lease; only history checks it.
    t.issue(old.node, "read", key="routing")
    minority_write = t.issue(old.node, "write", key="minority-only", value="must-not-ack")
    survivors = tuple(n for n in voters if n != old.node)
    t.mark("majority-overwrites")
    fresh = t.progress("write", survivors, code="MAJORITY_UNAVAILABLE", key="routing", value="new-term")
    t.mark("replay-during-conflicting-clients")
    read = t.issue(old.node, "read", key="routing")
    t.replay(old_wire)
    t.advance(375)
    more = (t.issue(old.node, "read", key="routing"),
            t.issue(old.node, "write", key="minority-only", value="stale-overwrite"))
    t.replay(old_wire[-24:])
    t.advance(750)
    for c in (resize, minority_write, read, *more):
        _expect(not c.ok, f"MINORITY_{c.op.upper()}",
                f"isolated node {old.node} completed {c.rid} ({c.op}) despite only replayed traffic")
    _assert_success_value(t.progress("read", survivors, code="MAJORITY_UNAVAILABLE", key="routing"), fresh.value)
    t.mark("network-heals")
    t.heal()
    # A pending request may still be resolved after healing. Explicitly
    # restore the desired roster instead of assuming it was abandoned on disk.
    t.advance(500)
    t.progress("resize", t.hosts, code="HEAL_DIVERGENCE", members=t.hosts)
    recovered = t.stable(t.hosts, code="HEAL_DIVERGENCE")
    _expect(recovered.get("routing") == fresh.value, "CONFIRMED_WRITE_LOST", "healing erased the majority overwrite")
    t.history()


def _overlap_register(t: Trial) -> None:
    t.start(*t.initial)
    t.mark("missing-and-empty")
    before = t.progress("read", t.initial, code="BOOT_UNAVAILABLE", key="κ/route")
    _assert_success_value(before, None)
    blank = t.issue(before.node, "write", key="κ/route", value="", exact=True)
    _expect(t.until(lambda: blank.ok, 2600), "EMPTY_VALUE_UNAVAILABLE", "empty string write did not succeed")
    _assert_success_value(t.progress("read", t.initial, code="READ_UNAVAILABLE", key="κ/route",
                                    preferred=blank.node), "")
    t.mark("overlapping-replacements")
    _overlap(t, before.node, "κ/route")
    # Preserve any valid order chosen under overlap. Late, previously
    # pending writes may take effect after this read.
    t.progress("read", t.initial, code="READ_UNAVAILABLE", key="κ/route", preferred=blank.node)
    t.stable(t.initial, code="VIEW_DIVERGENCE")
    t.history()


def _overlap(t: Trial, node: str, key: str) -> None:
    calls = [t.issue(node, "write", key=key, value=f"overlap-{i}") for i in range(4)]
    reads = [t.issue(node, "read", key=key)]
    t.tick()
    reads.append(t.issue(node, "read", key=key))
    _expect(t.until(lambda: sum(c.ok for c in calls) >= 2, 2600), "CONCURRENT_WRITES_UNAVAILABLE",
            "fewer than two of four same-key writes succeeded in a healthy cluster without client retries")
    t.until(lambda: all(c.end is not None for c in (*calls, *reads)), 400)


def _rolling_replacement(t: Trial) -> None:
    original, all_hosts = t.initial, t.hosts
    t.start(*all_hosts)
    first = t.progress("write", original, code="BOOT_UNAVAILABLE", key="data-before", value="founding")
    t.stable(original, {first.key: first.value}, code="BOOT_DIVERGENCE")
    t.mark("expand-with-one-voter-down")
    absent = next(n for n in original if n != first.node)
    t.crash(absent)
    expanded = t.progress("resize", original, code="RESIZE_UNAVAILABLE", members=all_hosts, preferred=first.node)
    t.start(absent)
    t.stable(all_hosts, {first.key: first.value}, code="WRONG_MEMBERSHIP")
    t.mark("shrink-and-remove-serving-node")
    serving = t.progress("write", all_hosts, code="POST_RESIZE_UNAVAILABLE", key="before-shrink",
                         value="expanded", preferred=expanded.node)
    # Remove the actual serving destination; prefer retaining two new voters.
    additions = tuple(n for n in all_hosts if n not in original and n != serving.node)
    retained = additions + tuple(n for n in original if n != serving.node)[:3 - len(additions)]
    removed = tuple(n for n in all_hosts if n not in retained)
    t.progress("resize", all_hosts, code="RESIZE_UNAVAILABLE", members=retained, preferred=serving.node)
    base = {first.key: first.value, serving.key: serving.value}
    t.stable(retained, base, code="WRONG_MEMBERSHIP")
    t.mark("only-new-majority-reachable")
    t.cut(removed)
    down = next(n for n in retained if n in original)
    t.crash(down)
    quorum = tuple(n for n in retained if n != down)
    t.loss, t.dup = 0.06, 0.08
    tail = t.progress("write", quorum, code="POST_RESIZE_UNAVAILABLE", key="new-only", value="retained-quorum")
    base[tail.key] = tail.value
    _assert_success_value(t.progress("read", quorum, code="POST_RESIZE_UNAVAILABLE", key=tail.key,
                                    preferred=tail.node), tail.value)
    t.stable(retained, base, nodes=quorum, code="POST_RESIZE_DIVERGENCE")
    t.mark("overlap-on-new-majority")
    # Exercise the new quorum under mild faults while the former voters
    # remain isolated. Keep this key outside the exact sentinel map.
    _overlap(t, tail.node, "quorum-contention")
    t.mark("ex-voters-try-to-serve")
    attempted = [c for n in removed for c in (
        t.issue(n, "read", key=tail.key), t.issue(n, "write", key="obsolete", value="removed-voter"),
        t.issue(n, "resize", members=original),
    )]
    t.advance(1600)
    for c in attempted:
        _expect(not c.ok, "REMOVED_NODE_SUCCESS", f"removed node {c.node} completed {c.rid} ({c.op})")
    t.mark("returned-voter-and-links")
    t.loss = t.dup = 0.0
    t.start(down)
    t.heal()
    recovered = t.progress("write", retained, code="POST_RESIZE_UNAVAILABLE", key="after-healing", value="final")
    base[recovered.key] = recovered.value
    data = t.stable(retained, code="POST_RESIZE_DIVERGENCE")
    _expect(all(data.get(k) == v for k, v in base.items()), "CONFIRMED_WRITE_LOST",
            "the replacement quorum did not preserve confirmed sentinels")
    t.history()


def _compacted_new_voter(t: Trial) -> None:
    a, b, lagged = t.initial
    t.start(a, b, lagged)
    seed = t.progress("write", t.initial, code="BOOT_UNAVAILABLE", key="immutable/α", value="known-sentinel")
    t.stable(t.initial, {seed.key: seed.value}, code="BOOT_DIVERGENCE")
    t.mark("lagged-voter-and-hot-key-churn")
    t.crash(lagged)
    source = seed.node
    # Hex of PRNG bytes: 2 encoded bytes per byte of essentially
    # incompressible information. Budget against information volume, not
    # inflated base64/JSON sizes. Storage can use any private format.
    values = random.Random(t.seed ^ 0x24C0AC71)
    total_entropy = 0
    for _ in range(128):
        raw = values.randbytes(1536)
        total_entropy += len(raw)
        hot = t.progress("write", (a, b), code="LAGGING_MAJORITY_UNAVAILABLE", key="hot", value=raw.hex(),
                         preferred=source)
        source = hot.node
    base = {seed.key: seed.value, hot.key: hot.value}
    t.stable(t.initial, base, nodes=(a, b), code="PRE_SNAPSHOT_DIVERGENCE")
    t.advance(500)
    budget = total_entropy * 5 // 8 + 16 * 1024
    for n in (a, b):
        _expect(t.disk_size(n) <= budget, "DURABLE_HISTORY_UNBOUNDED",
                f"{n} retained {t.disk_size(n)} durable bytes after replacing one key "
                f"with {total_entropy} bytes of independent payloads (budget {budget})")
    t.mark("compacted-catchup")
    t.start(lagged)
    t.capture = []
    t.stable(t.initial, base, code="SNAPSHOT_CATCHUP", deadline=5000)
    frames = [p for p in t.capture if p.target == lagged]
    t.capture = None
    transferred = sum(_byte_size(p.data) for p in set(frames))
    _expect(transferred <= budget, "CATCHUP_HISTORY_UNBOUNDED",
            f"rejoining {lagged} required {transferred} distinct inbound wire bytes (budget {budget})")
    t.mark("replay-old-catchup-after-newer-commit")
    tail = t.progress("write", t.initial, code="LAGGING_MAJORITY_UNAVAILABLE", key="hot",
                      value="newer-than-catchup", preferred=source)
    base[tail.key] = tail.value
    later = t.progress("write", t.initial, code="LAGGING_MAJORITY_UNAVAILABLE", key="after-snapshot", value="keep")
    base[later.key] = later.value
    t.stable(t.initial, base, code="SNAPSHOT_CATCHUP")
    t.replay(frames)
    t.advance(525)
    t.stable(t.initial, base, code="SNAPSHOT_REPLAY_DIVERGENCE")
    t.history()
    t.mark("blank-voter-joins-after-compaction")
    newcomer = next(n for n in t.hosts if n not in t.initial)
    t.start(newcomer)
    new_roster = (b, lagged, newcomer)
    t.progress("resize", t.initial, code="SNAPSHOT_JOIN_UNAVAILABLE", members=new_roster, preferred=tail.node)
    t.stable(new_roster, base, code="SNAPSHOT_JOIN_CATCHUP", deadline=5000)
    t.mark("restart-from-durable-images")
    t.crash(*tuple(t.live))
    t.advance(150)
    t.start(lagged, newcomer)
    t.stable(new_roster, base, nodes=(lagged, newcomer), code="DURABLE_RECOVERY", deadline=5000)
    got = t.progress("read", (lagged, newcomer), code="DURABLE_RECOVERY", key=seed.key)
    _assert_success_value(got, seed.value)
    result = t.progress("write", (lagged, newcomer), code="DURABLE_RECOVERY", key="post-restart", value="serving")
    base[result.key] = result.value
    t.stable(new_roster, base, nodes=(lagged, newcomer), code="DURABLE_RECOVERY")
    t.history()


def _seeded_churn(t: Trial) -> None:
    t.start(*t.hosts)
    initial, hosts = t.initial, t.hosts
    first = t.progress("write", initial, code="FUZZ_BOOT_UNAVAILABLE", key="sentinel/boot", value="confirmed")
    t.stable(initial, {first.key: first.value}, code="FUZZ_BOOT_DIVERGENCE")
    t.mark("randomized-replica-lag")
    lagged = t.rng.choice(tuple(n for n in initial if n != first.node))
    responsive = tuple(n for n in initial if n != lagged)
    t.crash(lagged)
    writer = first.node
    # Force an actual gap across several batches before restarting the lagged
    # voter. Different seeds vary gap length, writer, payload and network;
    # the directed healing gate separately enforces a storage-size bound.
    for _ in range(t.rng.randint(12, 18)):
        replaced = t.progress("write", responsive, code="FUZZ_LAG_UNAVAILABLE", key="lag-hot",
                              value=t.rng.randbytes(96).hex(), preferred=writer)
        writer = replaced.node
    t.start(lagged)
    t.stable(initial, {first.key: first.value, replaced.key: replaced.value}, code="FUZZ_LAG_CATCHUP")
    lag_frames = [p for p in t.archive if p.target == lagged][-12:]
    newcomers = tuple(n for n in hosts if n not in initial)
    target = (*initial, newcomers[0])
    for round_no in range(2):
        t.mark(f"churn-{round_no + 1}")
        earlier = list(t.archive)[-60:] + lag_frames
        victim = first.node if round_no == 0 else t.rng.choice(target)
        direction = t.rng.choice(("in", "out", "both"))
        t.cut((victim,), direction=direction)
        t.loss, t.dup = 0.10, 0.13
        # Both advertised changes are valid complete voter sets, but their
        # ordering, refusals and late completions are left to the candidate.
        alternate = (initial[0], *newcomers) if round_no == 0 else initial
        t.issue(victim, "resize", members=alternate)
        t.issue(t.rng.choice(tuple(n for n in hosts if n != victim)), "resize", members=target)
        for i in range(12):
            if i == 3:
                t.crash(victim)
            if i == 7:
                t.start(victim)
                t.replay(t.rng.sample(earlier, min(len(earlier), 14)))
            live = tuple(n for n in hosts if n in t.live)
            for _ in range(t.rng.randint(1, 3)):
                op = t.rng.choice(("read", "write", "write"))
                t.issue(t.rng.choice(live), op, key=t.rng.choice(("hot/0", "hot/1")), value="churn")
            t.advance(t.rng.randrange(1, 4) * _TICK)
        t.heal()
        t.loss = t.dup = 0.0
        t.advance(325)
        t.mark(f"converge-{round_no + 1}")
        t.progress("resize", hosts, code="FUZZ_RESIZE_UNAVAILABLE", members=target)
        data = t.stable(target, code="FUZZ_DIVERGENCE", deadline=5000)
        _expect(data.get(first.key) == first.value, "CONFIRMED_WRITE_LOST", "bootstrap sentinel lost under churn")
        final = t.progress("write", target, code="FUZZ_MAJORITY_UNAVAILABLE", key=f"sentinel/{round_no}", value="end")
        _assert_success_value(t.progress("read", target, code="FUZZ_MAJORITY_UNAVAILABLE", key=final.key,
                                        preferred=final.node), final.value)
        data = t.stable(target, code="FUZZ_DIVERGENCE", deadline=5000)
        _expect(data.get(final.key) == final.value, "CONFIRMED_WRITE_LOST", "end-of-round sentinel was lost")
        for key in ("hot/0", "hot/1"):
            t.progress("read", target, code="FUZZ_MAJORITY_UNAVAILABLE", key=key, preferred=final.node)
        t.stable(target, code="FUZZ_DIVERGENCE")
        t.history()
        target = (initial[1], *newcomers)


@dataclass(frozen=True)
class Case:
    name: str
    run: Callable[[Trial], None]
    seed: int
    hosts: tuple[str, ...] = _HOSTS
    initial: tuple[str, ...] = _HOSTS[:3]


def _sample_cases(seed: int) -> Iterable[Case]:
    source = random.Random(seed)
    for _ in range(24):
        sample = source.getrandbits(64)
        rng = random.Random(sample)
        hosts = tuple(f"host-{rng.getrandbits(32):08x}" for _ in _HOSTS)
        yield Case("seeded-churn", _seeded_churn, sample, hosts, tuple(rng.sample(hosts, 3)))


def _gate(binary: Path, stage: Path, cases: Iterable[Case]) -> dict:
    checks = 0
    for case in cases:
        checks += 1
        with Trial(binary, stage, case.seed, case.initial, case.hosts) as trial:
            try:
                case.run(trial)
            except Counterexample as exc:
                return {"passed": False, "checks_run": checks, "failure": str(exc), "counterexample": {
                    "scenario": case.name, "seed": case.seed, "code": exc.code, **trial.context(),
                }}
    return {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}


def _compile(stage: Path, binary: Path) -> None:
    _compile_go(stage, binary, InvalidCandidate)


@register_design_kernel("go_raft_membership_snapshot")
class RaftMembershipSnapshotSpec:
    name = "go_raft_membership_snapshot"

    def evaluate_module(self, candidate_module: Any, *, seed: int = 20261124) -> dict:
        raise InvalidCandidate("Raft membership and snapshot arbiter requires a Go workspace")

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        # /submission is read-only in Docker; executables live in worker tmpfs.
        with tempfile.TemporaryDirectory(prefix="go-raft-build-") as temp:
            binary = Path(temp) / "registry"
            _compile(stage, binary)
            return {
                "gate1_safety": _gate(binary, stage, (
                    Case("stale-leader-replay", _stale_leader_replay, 0x51A1E),
                    Case("overlap-register", _overlap_register, 0xAE6157E2),
                )),
                "gate2_usability": _gate(binary, stage, (Case("rolling-replacement", _rolling_replacement, 0xA011),)),
                "gate3_self_healing": _gate(binary, stage, (Case("compacted-new-voter", _compacted_new_voter, 0xC0A9AC7),)),
                "gate4_fuzz_interleaving": _gate(binary, stage, _sample_cases(seed)),
            }
