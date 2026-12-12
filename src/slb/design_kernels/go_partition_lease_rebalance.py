"""Black-box lease/time oracle and concurrent-history checks for the Go arbiter."""

from __future__ import annotations

import os
import random
import shutil
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession


@dataclass(frozen=True)
class Config:
    partitions: tuple[str, ...] = ("orders/0", "orders/1", "audit/λ")
    ttl: int = 10


Party = tuple[str, int]
_MAX_EPOCH = (1 << 64) - 1


class InvalidEpoch(Exception):
    """An observed claim token cannot be bound in this world."""


@dataclass(frozen=True)
class Slot:
    epoch: int = 0
    incumbent: Party | None = None
    expires: int = 0
    revoking: bool = False
    target: Party | None = None
    reserved_until: int = 0

    def released(self, when: int, ttl: int) -> Slot:
        return Slot(self.epoch, target=self.target, reserved_until=when + ttl if self.target else 0)

    def at(self, now: int, ttl: int) -> Slot:
        current = self.released(self.expires, ttl) if self.incumbent and self.expires <= now else self
        if current.reserved_until and current.reserved_until <= now:
            return Slot(self.epoch)
        return current

    def without(self, party: Party, now: int, ttl: int) -> Slot:
        current = replace(self, target=None, reserved_until=0) if self.target == party else self
        return current.released(now, ttl) if current.incumbent == party else current

    def view(self) -> dict:
        owner, session = self.incumbent or ("", 0)
        target, target_session = self.target or ("", 0)
        return {
            "owner": owner, "owner_session": session, "epoch": self.epoch, "expires_at": self.expires,
            "revoking": self.revoking, "target": target, "target_session": target_session,
            "reserved_until": self.reserved_until,
        }


@dataclass(frozen=True)
class World:
    ttl: int
    slots: tuple[tuple[str, Slot], ...]
    # (node, latest session, live?) retains a tombstone even after departure.
    members: tuple[tuple[str, int, bool], ...] = ()
    now: int = 0

    @classmethod
    def empty(cls, cfg: Config) -> World:
        return cls(cfg.ttl, tuple((part, Slot()) for part in sorted(cfg.partitions)))

    def snapshot(self) -> dict:
        loads = Counter(slot.incumbent for _, slot in self.slots if slot.incumbent)
        return {
            "now": self.now,
            "members": {node: {"session": sid, "load": loads[node, sid]}
                        for node, sid, live in self.members if live},
            "partitions": {part: slot.view() for part, slot in self.slots},
        }

    def update_member(self, party: Party, live: bool, retiring: Party | None) -> World:
        node, sid = party
        members = [(n, s, active) for n, s, active in self.members if n != node]
        members.append((node, sid, live))
        slots = self.slots if retiring is None else tuple(
            (part, slot.without(retiring, self.now, self.ttl)) for part, slot in self.slots
        )
        return replace(self, members=tuple(sorted(members)), slots=slots)

    def update_slot(self, part: str, new: Slot) -> World:
        return replace(self, slots=tuple((key, new if key == part else slot) for key, slot in self.slots))

    def transition(self, event: dict, actual: Any) -> tuple[World, dict]:
        op = event["op"]
        yes, no = {"accepted": True}, {"accepted": False}
        if op == "inspect":
            return self, {"snapshot": self.snapshot()}
        if op == "clock":
            now = max(self.now, event["at"])
            return replace(self, now=now, slots=tuple(
                (part, slot.at(now, self.ttl)) for part, slot in self.slots
            )), yes

        members = {node: (sid, live) for node, sid, live in self.members}
        node, sid = party = event.get("node", ""), event.get("session", 0)
        latest, live = members.get(node, (0, False))
        if op == "join":
            if sid > latest:
                return self.update_member(party, True, (node, latest) if live else None), yes
            return self, yes if live and sid == latest else no
        if op == "claim":
            no = {"accepted": False, "lease": None}
        if not live or sid != latest:
            return self, no
        if op == "leave":
            return self.update_member(party, False, party), yes

        part = event.get("partition", "")
        slot = dict(self.slots).get(part)
        if slot is None:
            return self, no
        if op == "claim":
            if slot.incumbent or (slot.target and slot.target != party):
                return self, no
            # The token is chosen by the submission, not by the oracle. Bind
            # the observed number only after checking eligibility/freshness.
            lease = actual.get("lease") if isinstance(actual, dict) else None
            epoch = lease.get("epoch") if isinstance(lease, dict) else None
            if type(epoch) is not int or not slot.epoch < epoch <= _MAX_EPOCH:
                raise InvalidEpoch(f"claim must issue an integer epoch greater than {slot.epoch}")
            deadline = self.now + self.ttl
            state = self.update_slot(part, Slot(epoch, party, deadline))
            return state, {"accepted": True, "lease": {"epoch": epoch, "expires_at": deadline}}

        if slot.incumbent != party or slot.epoch != event.get("epoch", 0):
            return self, no
        if op == "revoke_ack":
            if slot.revoking:
                return self.update_slot(part, slot.released(self.now, self.ttl)), yes
            return self, no
        if slot.revoking:
            return self, no
        if op == "validate_write":
            return self, yes
        if op == "renew":
            return self.update_slot(part, replace(slot, expires=self.now + self.ttl)), yes
        if op == "rebalance":
            target, target_sid = event.get("target", ""), event.get("target_session", 0)
            if target != node and members.get(target) == (target_sid, True):
                return self.update_slot(part, replace(slot, revoking=True, target=(target, target_sid))), yes
        return self, no


def _same(wanted: Any, actual: Any) -> bool:
    # Python would otherwise consider JSON booleans equal to integer fields.
    if type(wanted) is not type(actual):
        return False
    if isinstance(wanted, dict):
        return wanted.keys() == actual.keys() and all(_same(value, actual[key]) for key, value in wanted.items())
    if isinstance(wanted, list):
        return len(wanted) == len(actual) and all(_same(a, b) for a, b in zip(wanted, actual))
    return wanted == actual


class Counterexample(Exception):
    pass


def _event(op: str, **fields: Any) -> dict:
    return {"op": op, **fields}


class Trial:
    def __init__(self, session: ProcessSession, cfg: Config) -> None:
        self.session = session
        self.cfg = cfg
        self.states = {World.empty(cfg)}
        self.trace: list[dict] = []
        self.snapshots: list[dict] = []
        self.leases: list[dict] = []

    def call(self, op: str, **fields: Any) -> tuple[dict, dict]:
        request = {"op": op, **fields}
        frame: dict[str, Any] = {"request": request}
        self.trace.append(frame)
        response = self.session.call(request)
        frame["response"] = response
        if response.get("ok") is not True:
            raise Counterexample("bridge did not acknowledge the request")
        return response, frame

    def retain(self, event: dict, reply: dict) -> None:
        if event["op"] == "inspect":
            self.snapshots.append(reply["snapshot"])
        if event["op"] == "claim" and reply["lease"] is not None:
            self.leases.append(reply["lease"])

    def step(self, op: str, **fields: Any) -> dict:
        event = _event(op, **fields)
        response, frame = self.call("step", event=event)
        reply = response.get("reply")
        worlds = set()
        for before in self.states:
            try:
                after, expected = before.transition(event, reply)
            except InvalidEpoch as exc:
                frame["example_expected"] = str(exc)
                continue
            if _same(expected, reply):
                worlds.add(after)
            else:
                frame["example_expected"] = expected
        if not worlds:
            raise Counterexample(f"no legal linearization for {op}")
        frame.pop("example_expected", None)
        self.states = worlds
        self.retain(event, reply)
        return reply

    def batch(self, *events: dict) -> dict:
        response, _ = self.call("batch", events=list(events))
        replies, spans = response.get("replies"), response.get("spans")
        n = len(events)
        if (not isinstance(replies, list) or len(replies) != n
                or not isinstance(spans, list) or len(spans) != n
                or any(not isinstance(span, list) or len(span) != 2
                       or any(type(stamp) is not int for stamp in span) or span[0] >= span[1]
                       for span in spans)
                or {stamp for span in spans for stamp in span} != set(range(1, 2 * n + 1))):
            raise Counterexample("invalid concurrent operation history")
        # Only calls whose spans cannot overlap have a mandated order. Check
        # all other orders against both the replies and the ensuing inspection.
        predecessors = [sum(1 << j for j in range(n) if spans[j][1] < spans[i][0]) for i in range(n)]
        frontier = {(0, state) for state in self.states}
        for _ in events:
            successors = set()
            for used, state in frontier:
                for i, event in enumerate(events):
                    if used & (1 << i) or predecessors[i] & ~used:
                        continue
                    try:
                        after, expected = state.transition(event, replies[i])
                    except InvalidEpoch:
                        continue  # A different order may legally bind this token.
                    if _same(expected, replies[i]):
                        successors.add((used | (1 << i), after))
            frontier = successors
            if not frontier:
                raise Counterexample("no legal linearization for batch")
        self.states = {state for _, state in frontier}
        for event, reply in zip(events, replies):
            self.retain(event, reply)
        return self.step("inspect")["snapshot"]

    def check_retained(self) -> None:
        response, frame = self.call("retained")
        for key, saved in (("snapshots", self.snapshots), ("leases", self.leases)):
            if not _same(saved, response.get(key)):
                frame["example_expected"] = {key: saved}
                raise Counterexample(f"previously returned {key} changed")


def _node(party: Party) -> dict:
    return {"node": party[0], "session": party[1]}


def _slot(part: str, party: Party, epoch: int = 0) -> dict:
    return {"partition": part, **_node(party), "epoch": epoch}


def _target(party: Party) -> dict:
    return {"target": party[0], "target_session": party[1]}


def _incumbent(t: Trial, part: str, party: Party) -> dict:
    reply = t.step("claim", **_slot(part, party))
    if reply["lease"] is None:
        raise AssertionError("scenario did not arrange a claimable slot")
    return _slot(part, party, reply["lease"]["epoch"])


_A = ("worker/a", 2)
_B = ("worker/b", 7)
_C = ("worker/c", 1)


def _join(t: Trial, *parties: Party) -> None:
    for party in parties:
        t.step("join", **_node(party))


def _cooperative_fence(t: Trial) -> None:
    p, extra, *_ = t.cfg.partitions
    _join(t, _A, _B, _C)
    initial = _incumbent(t, p, _A)
    independent = _incumbent(t, extra, _A)
    t.step("validate_write", **initial)
    t.step("claim", **_slot(p, _A))
    t.step("claim", **_slot(p, _B))
    t.step("rebalance", **initial, **_target(_B))
    t.step("validate_write", **initial)
    t.step("renew", **initial)
    t.step("claim", **_slot(p, _B))
    t.step("rebalance", **initial, **_target(_C))
    t.step("revoke_ack", **{**initial, "session": _A[1] + 1})
    t.step("validate_write", **independent)
    t.step("revoke_ack", **independent)  # An active slot is not a revocation.
    t.step("inspect")
    t.step("revoke_ack", **initial)
    t.step("revoke_ack", **initial)
    new = _incumbent(t, p, _B)
    t.step("validate_write", **new)
    t.step("validate_write", **initial)
    t.step("validate_write", **{**new, "node": _C[0], "session": _C[1]})
    t.step("inspect")


def _bad_requests(t: Trial) -> None:
    p = t.cfg.partitions[0]
    t.step("claim", **_slot(p, _A))
    _join(t, _A, _B)
    valid = _incumbent(t, p, _A)
    for op in ("claim", "validate_write", "renew", "revoke_ack"):
        t.step(op, **{**valid, "partition": "unknown/99"})
    t.step("not_a_command", **valid)
    t.step("rebalance", **valid, **_target(_A))
    t.step("rebalance", **valid, **_target((_B[0], _B[1] - 1)))
    t.step("rebalance", **valid, **_target(_C))
    t.step("leave", **_node((_A[0], _A[1] - 1)))
    t.step("join", **_node((_A[0], _A[1] - 1)))
    t.step("validate_write", **{**valid, "epoch": 0})
    t.step("renew", **{**valid, "session": _A[1] - 1})
    t.step("validate_write", **valid)
    t.step("inspect")


def _reserved_handoff(t: Trial) -> None:
    p, extra, *_ = t.cfg.partitions
    _join(t, _A, _B, _C)
    old = _incumbent(t, p, _A)
    t.step("inspect")
    t.step("clock", at=3)
    t.step("renew", **old)
    _join(t, _A)  # Retransmitting a join must not tear down work.
    t.step("rebalance", **old, **_target(_B))
    t.step("clock", at=6)
    t.step("revoke_ack", **old)
    t.step("claim", **_slot(p, _C))
    t.step("inspect")
    t.step("claim", **_slot(p, (_B[0], _B[1] - 1)))
    _incumbent(t, extra, _C)  # Reservation does not block independent work.
    t.step("clock", at=15)
    t.step("claim", **_slot(p, _A))
    lease = _incumbent(t, p, _B)
    t.step("clock", at=17)
    t.step("renew", **lease)
    t.step("clock", at=2)
    t.step("validate_write", **lease)
    t.step("inspect")
    t.check_retained()


def _silent_owner(t: Trial) -> None:
    p, extra, *_ = t.cfg.partitions
    base = (1 << 60) - 4 * t.cfg.ttl
    ttl = t.cfg.ttl
    _join(t, _A, _B, _C)
    t.step("clock", at=base)
    old = _incumbent(t, p, _A)
    other = _incumbent(t, extra, _A)
    t.step("clock", at=base + ttl - 1)
    t.step("renew", **other)
    t.step("validate_write", **old)
    t.step("clock", at=base + ttl)
    t.step("inspect")
    t.step("renew", **old)
    t.step("validate_write", **old)
    t.step("validate_write", **other)
    new = _incumbent(t, p, _C)
    t.step("clock", at=base)  # A late tick cannot roll back TTL progression.
    t.step("renew", **old)
    t.step("validate_write", **new)
    t.step("clock", at=1 << 60)
    t.step("inspect")
    _incumbent(t, extra, _A)  # Silence ended its lease, not its membership.
    t.step("validate_write", **other)
    t.step("inspect")


def _skipped_reservation(t: Trial) -> None:
    p, extra, *_ = t.cfg.partitions
    ttl = t.cfg.ttl
    _join(t, _A, _B, _C)
    first = _incumbent(t, p, _A)
    early = _incumbent(t, extra, _A)
    t.step("rebalance", **first, **_target(_B))
    t.step("rebalance", **early, **_target(_C))
    t.step("clock", at=ttl)
    t.step("inspect")
    t.step("renew", **first)
    t.step("revoke_ack", **first)
    t.step("claim", **_slot(p, _C))
    t.step("clock", at=ttl + 1)
    middle = _incumbent(t, extra, _C)
    t.step("rebalance", **middle, **_target(_B))
    # The first reservation expires at 2*TTL. The new blocker has a later
    # deadline, so only the subsequent jump crosses both of its deadlines.
    t.step("clock", at=2 * ttl)
    t.step("inspect")
    _incumbent(t, p, _C)
    t.step("clock", at=4 * ttl + 1)
    t.step("inspect")
    _incumbent(t, extra, _A)
    t.check_retained()


def _member_turnover(t: Trial) -> None:
    p, q, r, s, u = t.cfg.partitions
    _join(t, _A, _B, _C)
    a_p = _incumbent(t, p, _A)
    a_q = _incumbent(t, q, _A)
    b_r = _incumbent(t, r, _B)
    c_s = _incumbent(t, s, _C)
    b_u = _incumbent(t, u, _B)
    t.step("rebalance", **a_p, **_target(_B))
    t.step("rebalance", **b_r, **_target(_A))
    t.step("rebalance", **c_s, **_target(_A))
    t.step("rebalance", **b_u, **_target(_C))
    t.step("revoke_ack", **c_s)  # A is reserved here; A is still pending on r.
    t.step("inspect")
    t.step("leave", **_node(_A))
    t.step("leave", **_node(_A))
    t.step("inspect")
    t.step("join", **_node(_A))
    t.step("validate_write", **b_r)  # Losing the nominee must not unfence.
    t.step("revoke_ack", **b_r)
    _incumbent(t, s, _B)
    _incumbent(t, q, _C)
    _incumbent(t, r, _C)
    t.step("revoke_ack", **a_p)
    t.step("renew", **a_q)
    b2 = (_B[0], (1 << 64) - 1)
    _join(t, b2)  # Atomically clear B's active slot, blocker and reservation.
    t.step("inspect")
    t.step("leave", **_node(_B))
    t.step("join", **_node(_B))
    t.step("revoke_ack", **b_u)
    _incumbent(t, u, _C)
    _incumbent(t, s, b2)
    _incumbent(t, p, _C)
    t.step("inspect")
    t.check_retained()


def _max_clock(t: Trial) -> None:
    p, q = t.cfg.partitions
    _join(t, _A, _B)
    first = _incumbent(t, p, _A)
    t.step("rebalance", **first, **_target(_B))
    t.step("clock", at=1 << 60)
    t.step("inspect")  # The handoff reservation lasts beyond max input time.
    _incumbent(t, p, _B)
    second = _incumbent(t, q, _A)
    t.step("rebalance", **second, **_target(_B))
    t.step("leave", **_node(_A))
    t.step("inspect")
    _incumbent(t, q, _B)
    t.step("inspect")
    t.check_retained()


def _aba(t: Trial, part: str, owner: Party, target: Party, next_target: Party) -> None:
    old = _incumbent(t, part, owner)
    t.step("rebalance", **old, **_target(target))
    t.step("revoke_ack", **old)
    transferred = _incumbent(t, part, target)
    t.step("rebalance", **transferred, **_target(owner))
    t.step("revoke_ack", **transferred)
    returned = _incumbent(t, part, owner)
    t.step("rebalance", **returned, **_target(next_target))
    # The same member came back to the same partition but this is a different
    # fenced lease. The old ACK must be rejected in *every* possible order.
    t.batch(_event("revoke_ack", **old), _event("claim", **_slot(part, next_target)),
            _event("validate_write", **returned), _event("inspect"))
    t.batch(_event("revoke_ack", **returned), _event("claim", **_slot(part, next_target)),
            _event("claim", **_slot(part, target)), _event("inspect"))


def _interleave(t: Trial, rng: random.Random) -> None:
    parts, ttl = t.cfg.partitions, t.cfg.ttl
    prefix = f"zone-{rng.getrandbits(32):08x}"
    nodes = [f"{prefix}/worker {i}/ζ" for i in range(rng.randint(3, 6))]
    parties = [(node, rng.randrange(1, 100)) for node in nodes]
    _join(t, *parties)
    t.step("inspect")

    hot, cold = parts[:2]
    _aba(t, hot, *parties[:3])
    first, second, third = parties[:3]
    owner = _incumbent(t, cold, first)
    t.step("clock", at=ttl - 1)
    snapshot = t.batch(_event("clock", at=ttl), _event("renew", **owner),
                       _event("rebalance", **owner, **_target(second)),
                       _event("claim", **_slot(cold, second)), _event("claim", **_slot(cold, third)),
                       _event("inspect"))

    # Mix stale messages with currently observed identities. Batch schedules
    # vary with Go, while every verdict is checked against the legal histories.
    remembered = [owner]
    for _ in range(25):
        for part, view in snapshot["partitions"].items():
            if view["owner"]:
                remembered.append(_slot(part, (view["owner"], view["owner_session"]), view["epoch"]))
        events = []
        hot = rng.choice(parts)
        for op in rng.choices(("join", "leave", "claim", "renew", "rebalance", "revoke_ack",
                               "validate_write", "clock", "inspect"),
                              weights=(3, 2, 7, 3, 4, 4, 3, 3, 1), k=rng.randint(3, 6)):
            part = hot if rng.randrange(4) else rng.choice(parts)
            view = snapshot["partitions"][part]
            node = rng.choice(nodes)
            member = snapshot["members"].get(node)
            sid = member["session"] if member else rng.randint(1, 100)
            if op == "join":
                next_sid = max(1, sid + rng.choice((-1, 0, 1, 4)))
                events.append(_event(op, **_node((node, next_sid))))
            elif op == "leave":
                events.append(_event(op, **_node((node, sid if rng.randrange(4) else sid + 1))))
            elif op == "claim":
                events.append(_event(op, **_slot(part, (node, sid))))
            elif op == "clock":
                at = max(0, snapshot["now"] + rng.choice((-ttl, 0, 1, ttl, 2 * ttl + 1)))
                events.append(_event(op, at=at))
            elif op == "inspect":
                events.append(_event(op))
            else:
                identity = _slot(part, (view["owner"], view["owner_session"]), view["epoch"]) if view["owner"] else None
                if identity is None or not rng.randrange(3):
                    identity = rng.choice(remembered)
                target = _target((node, sid)) if op == "rebalance" else {}
                events.append(_event(op, **identity, **target))
        snapshot = t.batch(*events)

    # After all leases/reservations expire, even the most churned partitions
    # must be reusable. Retain and compare earlier independent observations.
    t.step("clock", at=snapshot["now"] + 3 * ttl)
    survivor = (f"{prefix}/replacement", 1)
    _join(t, survivor)
    for part in parts:
        key = _incumbent(t, part, survivor)
        t.step("validate_write", **key)
    t.step("inspect")
    t.check_retained()


@dataclass(frozen=True)
class Case:
    name: str
    run: Callable[[Trial], None]
    cfg: Config = Config()
    seed: int | None = None


def _sample_cases(seed: int) -> Iterable[Case]:
    rng = random.Random(seed)
    for _ in range(24):
        trial_seed = rng.getrandbits(64)
        prefix = f"topic-{rng.getrandbits(32):08x}"
        cfg = Config(tuple(f"{prefix}/分片/{i}" for i in range(rng.randint(2, 8))), rng.randint(1, 23))
        yield Case("concurrent-interleaving", lambda trial, s=trial_seed: _interleave(trial, random.Random(s)),
                   cfg, trial_seed)


def _gate(binary: Path, stage: Path, cases: Iterable[Case]) -> dict:
    checks = 0
    for case in cases:
        checks += 1
        trace: list[dict] = []
        try:
            with ProcessSession([str(binary)], cwd=stage, call_timeout=10.0) as session:
                trial = Trial(session, case.cfg)
                trace = trial.trace
                trial.call("init", config=asdict(case.cfg))
                case.run(trial)
        except (Counterexample, InvalidCandidate, ProcessKernelError, TimeoutError) as exc:
            if not trace:
                raise  # A launch failure without a request is infrastructure.
            return {"passed": False, "checks_run": checks, "failure": str(exc), "counterexample": {
                "scenario": case.name, "seed": case.seed, "config": asdict(case.cfg), "trace": trace,
            }}
    return {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}


def _compile(stage: Path, binary: Path) -> None:
    go = shutil.which("go")
    if go is None:
        raise RuntimeError("Go 1.22+ must be installed on PATH")
    for required in ("go.mod", "contract.go", "harness_main.go"):
        if not (stage / required).is_file():
            raise RuntimeError(f"missing staged Go harness file: {required}")
    env = {**os.environ, "CGO_ENABLED": "0", "GOENV": "off", "GOFLAGS": "", "GOPROXY": "off",
           "GOSUMDB": "off", "GOTOOLCHAIN": "local", "GOWORK": "off"}
    result = subprocess.run(
        [go, "build", "-gcflags=-lang=go1.22", "-o", str(binary), "contract.go", "solution.go", "harness_main.go"],
        cwd=stage, env=env, capture_output=True, timeout=65,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        raise InvalidCandidate(f"go build failed ({result.returncode}): {detail[:1500]}")


@register_design_kernel("go_partition_lease_rebalance")
class PartitionLeaseRebalanceSpec:
    name = "go_partition_lease_rebalance"

    def evaluate_module(self, candidate_module: Any, *, seed: int = 20261124) -> dict:
        raise InvalidCandidate("partition lease rebalance requires a Go workspace")

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        with tempfile.TemporaryDirectory(prefix="go-lease-build-", dir=stage) as temp:
            binary = Path(temp) / "arbiter"
            _compile(stage, binary)
            return {
                "gate1_safety": _gate(binary, stage, (
                    Case("cooperative-fence", _cooperative_fence), Case("invalid-identities", _bad_requests),
                )),
                "gate2_usability": _gate(binary, stage, (Case("reserved-handoff", _reserved_handoff),)),
                "gate3_self_healing": _gate(binary, stage, (
                    Case("silent-owner", _silent_owner, Config(ttl=1 << 50)),
                    Case("skipped-reservation", _skipped_reservation),
                    Case("member-turnover", _member_turnover, Config(("p0", "p1", "p2", "p3", "p4"))),
                    Case("max-clock", _max_clock, Config(("a", "b"), 1 << 60)),
                )),
                "gate4_fuzz_interleaving": _gate(binary, stage, _sample_cases(seed)),
            }
