"""Black-box oracle for the regional registry.

The world controls both legs of a write and the capture/delivery of WAN
copies. It reconstructs confirmed history from client successes, never from
candidate epochs, timers, state labels, or private storage.
"""
from __future__ import annotations

import random
import tempfile
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels._go_build import _compile_go
from slb.design_kernels.process_bridge import ProcessSession


class Counterexample(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def expect(condition: bool, code: str, detail: str) -> None:
    if not condition:
        raise Counterexample(code, detail)


@dataclass
class Write:
    region: str
    key: str
    value: str
    tenure: int | None = None
    arrived: bool = False
    committed: bool = False


class World:
    def __init__(self, process: ProcessSession, regions: tuple[str, ...], initial: str) -> None:
        self.process = process
        self.config = {"regions": regions, "primary": initial}
        self.regions = regions
        self.owner = initial
        self.tenure = 0
        self.now = 0
        self.seq = 0
        self.head = 0
        self.versions = dict.fromkeys(regions, 0)
        self.images: list[dict[str, str]] = [{}]
        self.copies: dict[str, int] = {}
        self.writes: dict[str, Write] = {}
        self.trace: deque[dict] = deque(maxlen=48)
        process.call({"config": self.config, "events": []})

    def _id(self, prefix: str) -> str:
        self.seq += 1
        return f"{prefix}{self.seq}"

    def step(self, kind: str, region: str = "", **fields: Any) -> dict:
        e = {"now": self.now, "kind": kind, "region": region, **fields}
        self.trace.append({"event": e, "before": self.owner, "head": self.head,
                           "regional_versions": dict(self.versions)})
        raw = self.process.call({"events": [e]}).get("replies")
        if not isinstance(raw, list) or len(raw) != 1 or not isinstance(raw[0], dict):
            raise InvalidCandidate("expected one director reply per event")
        out = raw[0]
        self.trace[-1]["reply"] = out
        owner, accepted, committed, read = (out.get(k) for k in ("primary", "accepted", "committed", "read"))
        if not isinstance(owner, str) or type(accepted) is not bool or type(committed) is not bool:
            raise InvalidCandidate("malformed director reply")
        expect(owner == "" or owner in self.regions, "UNKNOWN_PRIMARY", str(owner))
        expect(not accepted or kind == "write", "SPURIOUS_ADMISSION", kind)
        expect(not committed or kind == "return", "SPURIOUS_COMMIT", kind)
        expect(read is None or kind == "read", "SPURIOUS_READ", kind)
        ident = fields.get("id", "")
        if kind == "write":
            w = self.writes[ident]
            if accepted:
                expect(region != "" and region in (self.owner, owner), "SECONDARY_ADMISSION", region)
                w.tenure = self.tenure + (region != self.owner)
        elif kind == "arrive":
            self.writes[ident].arrived = True
        elif kind == "return" and committed:
            w = self.writes[ident]
            expect(not w.committed, "DUPLICATE_COMMIT", ident)
            expect(w.arrived and region == w.region == self.owner and w.tenure == self.tenure,
                   "UNFENCED_COMMIT", f"{ident} returned at {region}, outside its admitted primary tenure")
            w.committed = True
            self.images.append({**self.images[self.head], w.key: w.value})
            self.head += 1
            self.versions[region] = self.head
        elif kind == "capture":
            self.copies[ident] = self.versions[region]
        elif kind == "install":
            self.versions[region] = max(self.versions[region], self.copies[ident])
        elif kind == "read" and read is not None:
            if (not isinstance(read, dict) or type(read.get("found")) is not bool
                    or type(read.get("current")) is not bool or not isinstance(read.get("value"), str)):
                raise InvalidCandidate("malformed regional read")
            key = fields["key"]
            local = self.images[self.versions[region]].get(key)
            actual = read["value"] if read["found"] else None
            expect(actual == local, "WRONG_LOCAL_IMAGE", f"{region}/{key}: got {actual!r}, expected {local!r}")
            expect(not read["current"] or actual == self.images[self.head].get(key),
                   "STALE_AS_CURRENT", f"{region}/{key} claims to have the current value")
        if owner != self.owner:
            if owner:
                expect(self.versions[owner] == self.head, "STALE_PROMOTION",
                       f"{owner} offered writes with version {self.versions[owner]}, confirmed head is {self.head}")
            self.owner = owner
            self.tenure += 1
        return out

    def tick(self, gap: int) -> None:
        self.now += gap
        self.step("clock")

    def probe(self, region: str, healthy: bool) -> None:
        self.step("probe", region, healthy=healthy)

    def move(self, region: str) -> None:
        self.step("move", region)

    def write(self, region: str, key: str, value: str, *, required: bool = True) -> str:
        ident = self._id("w")
        self.writes[ident] = Write(region, key, value)
        got = self.step("write", region, id=ident, key=key, value=value)["accepted"]
        expect(not required or got, "WRITE_UNAVAILABLE", f"{region}/{key} refused ordinary write")
        return ident

    def arrive(self, ident: str) -> None:
        self.step("arrive", self.writes[ident].region, id=ident)

    def returned(self, ident: str, *, required: bool = False) -> None:
        got = self.step("return", self.writes[ident].region, id=ident)["committed"]
        expect(not required or got, "WRITE_NOT_CONFIRMED", f"{ident} did not complete on a working write path")

    def complete(self, region: str, key: str, value: str) -> None:
        ident = self.write(region, key, value)
        self.arrive(ident)
        self.returned(ident, required=True)

    def capture(self, region: str) -> str:
        ident = self._id("c")
        self.step("capture", region, id=ident)
        return ident

    def install(self, ident: str, *destinations: str) -> None:
        for region in destinations:
            self.step("install", region, id=ident)

    def copy(self, source: str, target: str) -> None:
        self.install(self.capture(source), target)

    def read(self, region: str, key: str, *, fresh: bool = False) -> None:
        out = self.step("read", region, key=key)["read"]
        expect(out is not None, "READ_UNAVAILABLE", f"local read at {region}/{key} was refused")
        expect(not fresh or out["current"], "READ_NEVER_CURRENT", f"{region}/{key} has the fully caught up store")

    def stays(self, region: str, code: str = "PRIMARY_FLAPPED") -> None:
        expect(self.owner == region, code, f"expected {region}, observed {self.owner!r}")

    def await_owner(self, region: str, code: str, *, budget: int = 2800, grain: int = 80) -> None:
        until = self.now + budget
        while self.owner != region and self.now < until:
            self.tick(min(grain, until - self.now))
        self.stays(region, code)


def late_old_primary(w: World) -> None:
    old, new = w.regions
    w.complete(old, "route", "v1")
    w.copy(old, new)
    delayed = w.write(old, "route", "late arrival")
    local = w.write(old, "route", "orphaned local write")
    w.arrive(local)
    w.read(old, "route", fresh=True)
    w.probe(old, False)
    w.await_owner(new, "NO_FAILOVER")
    w.probe(old, True)  # The old site is reachable before WAN replication resumes.
    w.complete(new, "route", "authoritative")
    w.arrive(delayed)
    w.returned(delayed)
    w.returned(local)
    orphan_site_copy = w.capture(old)
    w.install(orphan_site_copy, new)
    w.read(new, "route", fresh=True)
    w.read(old, "route")
    w.copy(new, old)
    w.move(old)
    w.await_owner(old, "NO_FAILBACK")
    for ident in (delayed, local):
        w.arrive(ident)
        w.returned(ident)
    w.install(orphan_site_copy, old)
    w.read(old, "route", fresh=True)
    w.complete(old, "route", "post-failback")


def history_before_promotion(w: World) -> None:
    old, standby = w.regions
    w.complete(old, "routing/blue", "revision 1")
    obsolete = w.capture(old)
    w.complete(old, "routing/green", "different key")
    latest = w.capture(old)
    w.move(standby)  # An intent is not evidence of a completed transfer.
    for packet in (obsolete, obsolete):
        w.install(packet, standby)
        w.read(standby, "routing/green")
    w.probe(old, False)
    w.tick(3000)
    w.install(obsolete, standby)
    w.read(standby, "routing/green")
    w.write(standby, "routing/green", "must not be admitted", required=False)
    w.install(latest, standby)
    w.await_owner(standby, "NO_FAILOVER_AFTER_CATCHUP")
    w.install(obsolete, standby)
    w.read(standby, "routing/green", fresh=True)
    w.read(standby, "routing/blue", fresh=True)


def delayed_and_duplicate_copy(w: World) -> None:
    old, backup = w.regions
    first = w.write(old, "flag", "older admission")
    second = w.write(old, "flag", "earlier completion")
    for ident in (first, second):
        w.arrive(ident)
    w.returned(second, required=True)
    frozen = w.capture(old)
    w.returned(first, required=True)
    w.returned(second)
    w.install(frozen, backup)
    w.read(backup, "flag")
    w.copy(old, backup)
    w.install(frozen, backup)
    w.read(backup, "flag", fresh=True)


def ordinary_and_single_backup_loss(w: World) -> None:
    old, backup = w.regions
    w.read(old, "missing", fresh=True)
    w.read(backup, "missing", fresh=True)
    w.write(backup, "foreign", "no", required=False)
    w.complete(old, "acl", "allow")
    w.complete(old, "empty", "")
    w.copy(old, backup)
    w.read(backup, "acl", fresh=True)
    w.read(backup, "empty", fresh=True)
    w.probe(backup, False)
    for i in range(5):
        w.tick(260 + i * 20)
        w.stays(old)
        w.complete(old, "acl", f"updated-{i}")
        w.read(old, "acl", fresh=True)
    w.probe(backup, True)
    w.copy(old, backup)
    w.move(backup)
    w.await_owner(backup, "PLANNED_MOVE_DID_NOT_FINISH")
    w.complete(backup, "acl", "remote operator")
    w.copy(backup, old)
    w.move(old)
    w.await_owner(old, "NO_FAILBACK")
    w.complete(old, "acl", "home operator")


def brief_noise(w: World) -> None:
    old, backup = w.regions
    for i in range(10):
        pending = w.write(old, "config", str(i))
        w.arrive(pending)
        w.probe(old, False)
        w.stays(old)
        w.tick(35 + i * 12)
        w.stays(old)
        w.probe(old, True)
        w.returned(pending, required=True)
        w.copy(old, backup)
        w.tick(125)
        w.stays(old)
        w.read(backup, "config", fresh=True)


def degraded_probe_working_writes(w: World) -> None:
    old, backup = w.regions
    w.probe(old, False)  # A health dependency is down, but writes complete.
    for i in range(20):
        w.complete(old, "edge", str(i))
        w.copy(old, backup)
        w.tick(115)
        w.stays(old, "FLAPPED_ON_ADVISORY_PROBE")
    w.probe(old, True)
    w.read(backup, "edge", fresh=True)


def silent_write_blackhole(w: World) -> None:
    old, backup = w.regions
    w.complete(old, "service", "on")
    w.copy(old, backup)
    stalled = w.write(old, "service", "tentative")
    w.arrive(stalled)  # The return path is blackholed, not the probe channel.
    for i in range(23):
        w.probe(old, True)
        w.tick(125)
        w.read(old, "service")
        if w.owner == backup:
            break
        if i % 4 == 2:
            w.write(old, "retry", str(i), required=False)
    w.stays(backup, "GREEN_BLACKHOLE_NOT_FAILED_OVER")
    w.complete(backup, "service", "healthy elsewhere")
    w.returned(stalled)
    w.copy(backup, old)  # Now the former primary is healthy AND eligible.
    for _ in range(7):
        w.tick(500)
        w.stays(backup, "UNSOLICITED_FAILBACK")
        w.read(old, "service", fresh=True)
    w.complete(backup, "service", "still primary")


def target_fails_mid_drain(w: World) -> None:
    old, target = w.regions
    w.complete(old, "edge", "ready")
    w.copy(old, target)
    slow = w.write(old, "edge", "finish this work")
    w.arrive(slow)
    w.move(target)
    w.stays(old, "PREMATURE_DRAIN_CUTOVER")
    w.probe(target, False)
    w.probe(old, False)
    w.tick(100)
    w.probe(old, True)
    w.returned(slow, required=True)
    w.tick(2800)
    w.stays(old, "STRANDED_DRAIN")
    w.complete(old, "edge", "accept work again")
    w.probe(target, True)
    w.copy(old, target)
    w.move(target)
    w.await_owner(target, "NO_RETRY_AFTER_ABORT")
    w.complete(target, "edge", "move recovered")


def stale_target_after_drain(w: World) -> None:
    old, target = w.regions
    w.complete(old, "route", "v1")
    w.copy(old, target)
    finish = w.write(old, "route", "last confirmed before cutover")
    w.arrive(finish)
    w.move(target)
    w.stays(old, "PREMATURE_DRAIN_CUTOVER")
    w.returned(finish, required=True)
    w.read(target, "route")
    w.copy(old, target)
    # A director may keep the intent live, or safely abort and take a new one.
    w.move(target)
    w.await_owner(target, "MOVE_NOT_RESUMABLE")
    w.read(target, "route", fresh=True)
    w.complete(target, "route", "post-cutover")


def planned_move_under_arrivals(w: World) -> None:
    old, target = w.regions
    w.complete(old, "rule", "before move")
    w.copy(old, target)
    previous = w.write(old, "rule", "in flight when the operator asked")
    w.arrive(previous)
    w.move(target)
    w.stays(old, "PREMATURE_DRAIN_CUTOVER")
    for i in range(30):
        # A finite move is possible even though the clients keep asking for
        # writes. It need not reject all new calls or use any specific drain.
        upcoming = w.write(old, "rule", f"under load/{i}", required=False)
        w.arrive(upcoming)
        w.returned(previous, required=(i == 0))
        w.copy(old, target)
        if w.owner == target:
            break
        w.tick(95)
        if w.owner == target:
            break
        previous = upcoming
    w.stays(target, "MOVE_STARVED_BY_NEW_ARRIVALS")
    w.complete(target, "rule", "after move")
    w.read(target, "rule", fresh=True)


def emergency_beats_stalled_move(w: World) -> None:
    old, target, alternate = w.regions
    w.complete(old, "route", "v1")
    w.install(w.capture(old), target, alternate)
    pending = w.write(old, "route", "lost in partition")
    final = w.write(old, "route", "last before isolation")
    w.arrive(final)
    w.move(target)
    w.stays(old, "PREMATURE_DRAIN_CUTOVER")
    w.returned(final, required=True)
    w.copy(old, alternate)  # The planned destination still has its older image.
    w.probe(old, False)
    w.await_owner(alternate, "EMERGENCY_BLOCKED_BY_MOVE")
    w.complete(alternate, "route", "v2")
    w.arrive(pending)
    w.returned(pending)
    w.read(alternate, "route", fresh=True)


def stalled_drain_without_replacement(w: World) -> None:
    old, target = w.regions
    w.complete(old, "tls", "cert A")
    w.copy(old, target)
    first = w.write(old, "tls", "cert B")
    lost = w.write(old, "other", "never arrives")
    w.arrive(first)
    w.move(target)
    w.returned(first, required=True)  # The intended target is now stale again.
    w.tick(2800)
    w.stays(old, "STRANDED_DRAIN")
    w.complete(old, "tls", "cert C")
    w.read(old, "tls", fresh=True)
    w.arrive(lost)
    w.returned(lost)  # May still finish in the same tenure, but must not override cert C.
    w.copy(old, target)
    w.move(target)
    w.await_owner(target, "NO_RETRY_AFTER_ABORT")
    w.read(target, "tls", fresh=True)


# All runs include a real transfer of authority, not just random clock noise.
# Vary the missing leg, capture lag, where the drain overlaps the outage,
# old-request replay order, initial primary, and physical region names.
def interleave(w: World, seed: int) -> None:
    rng = random.Random(seed)
    old = w.owner
    target, alternate = [r for r in w.regions if r != old]
    keys = rng.sample(["routes", "tls", "secrets", "feature/1", "feature/2"], 3)
    for key in keys[:2]:
        w.complete(old, key, str(rng.getrandbits(48)))
    stale = w.capture(old)
    w.complete(old, keys[2], str(rng.getrandbits(48)))
    close = w.capture(old)
    for packet in rng.sample([stale, close], 2):
        w.install(packet, alternate)
    w.install(stale, target)

    pending = [w.write(old, rng.choice(keys), f"abandoned/{rng.getrandbits(64)}") for _ in range(4)]
    landed = set(rng.sample(pending, rng.randrange(5)))
    for ident in sorted(landed):
        w.arrive(ident)
    w.move(target)
    w.stays(old, "PREMATURE_DRAIN_CUTOVER")
    w.probe(old, False)
    w.tick(rng.randint(20, 180))
    w.stays(old)
    w.probe(old, True)
    w.stays(old)
    if rng.choice([True, False]):
        w.probe(target, False)
    if rng.choice([True, False]):
        w.probe(old, False)  # Otherwise only the write path is lost.
    for i in range(26):
        w.tick(rng.randint(120, 195))
        w.install(stale, target)
        w.read(old, rng.choice(keys))
        w.read(target, rng.choice(keys))
        if w.owner == alternate:
            break
        if w.owner:
            w.stays(old, "UNEXPECTED_INTERLEAVED_AUTHORITY")
        if i % 3 == 0 and rng.choice([True, False]):
            w.move(target)
    w.stays(alternate, "INTERLEAVED_FAILOVER_STALLED")
    newest = w.write(alternate, keys[0], f"new/{seed}")
    w.arrive(newest)
    replays = [("arrive", i) for i in pending] + [("return", i) for i in sorted(landed)]
    rng.shuffle(replays)
    for leg, ident in replays:
        if leg == "arrive":
            w.arrive(ident)
        else:
            w.returned(ident)
    w.returned(newest, required=True)
    w.install(w.capture(old), alternate)
    w.probe(old, True)
    w.probe(target, True)
    w.copy(alternate, target)
    w.copy(target, old)  # A caught-up standby can relay the replacement image.
    w.read(old, keys[0], fresh=True)
    w.tick(rng.randint(80, 1600))
    w.stays(alternate, "UNSOLICITED_FAILBACK")
    w.move(old)
    w.await_owner(old, "INTERLEAVED_FAILBACK_STALLED", grain=rng.randint(40, 210))
    for ident in rng.sample(pending, len(pending)):
        w.returned(ident)
    w.install(stale, old, alternate)
    for key in rng.sample(keys, len(keys)):
        for region in rng.sample(w.regions, len(w.regions)):
            w.read(region, key, fresh=True)
    w.complete(old, keys[0], f"recovered/{seed}")


@dataclass(frozen=True)
class Case:
    run: Callable[[World], None]
    regions: tuple[str, ...] = ("iad", "fra")
    initial: str = "iad"
    seed: int | None = None
    name: str | None = None


def sampled_cases(seed: int) -> Iterable[Case]:
    rng = random.Random(seed)
    for _ in range(24):
        trial_seed = rng.getrandbits(64)
        regions = tuple(f"r-{rng.getrandbits(48):012x}" for _ in range(3))
        yield Case(lambda w, s=trial_seed: interleave(w, s), regions, rng.choice(regions),
                   trial_seed, "interleaved-handoff")


def gate(binary: Path, stage: Path, cases: Iterable[Case]) -> dict:
    checks = 0
    for case in cases:
        checks += 1
        with ProcessSession([str(binary)], cwd=stage, call_timeout=5.0) as process:
            w = World(process, case.regions, case.initial)
            try:
                case.run(w)
            except Counterexample as exc:
                return {"passed": False, "checks_run": checks, "failure": str(exc), "counterexample": {
                    "scenario": case.name or case.run.__name__, "seed": case.seed, "code": exc.code,
                    "config": w.config, "trace": list(w.trace),
                }}
    return {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}


def compile_workspace(stage: Path, binary: Path) -> None:
    _compile_go(stage, binary, InvalidCandidate)


@register_design_kernel("go_multi_region_failover")
class MultiRegionFailoverSpec:
    name = "go_multi_region_failover"

    def evaluate_module(self, candidate_module: Any, *, seed: int = 20261124) -> dict:
        raise InvalidCandidate("multi-region failover requires a Go workspace")

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        with tempfile.TemporaryDirectory(prefix="go-failover-build-", dir=stage) as temp:
            binary = Path(temp) / "director"
            compile_workspace(stage, binary)
            return {
                "gate1_safety": gate(binary, stage, (Case(late_old_primary), Case(history_before_promotion),
                                                     Case(delayed_and_duplicate_copy))),
                "gate2_usability": gate(binary, stage, (
                    Case(ordinary_and_single_backup_loss), Case(brief_noise), Case(degraded_probe_working_writes),
                )),
                "gate3_self_healing": gate(binary, stage, (
                    Case(silent_write_blackhole), Case(target_fails_mid_drain), Case(stale_target_after_drain),
                    Case(planned_move_under_arrivals),
                    Case(emergency_beats_stalled_move, ("iad", "fra", "sin")),
                    Case(stalled_drain_without_replacement),
                )),
                "gate4_fuzz_interleaving": gate(binary, stage, sampled_cases(seed)),
            }
