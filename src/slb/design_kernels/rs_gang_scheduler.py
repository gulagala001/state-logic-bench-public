"""Externally observed allocation, completion, grace, recovery and progress.

The model never chooses a placement or an eviction order for the candidate.
Partition, release and report delivery are separate: a worker can vanish with
its allocation still present, and a report cannot affect a replacement run.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessSession
from slb.design_kernels.rs_segmented_log_compactor import _compile

Machine = tuple[int, int]
Resources = tuple[int, int]
FUZZ_SEEDS = 32
LOSS_OBSERVATION_WINDOW = 32


@dataclass(frozen=True)
class Demand:
    width: int
    cpu: int
    gpu: int
    priority: int


@dataclass
class Run:
    attempt: int
    crew: frozenset[Machine]
    held: set[Machine]
    finished: set[Machine] = field(default_factory=set)
    checkpoint: int | None = None
    broken: bool = False


class Counterexample(AssertionError):
    def __init__(self, failure: str, details: dict[str, Any]):
        super().__init__(failure)
        self.details = details


class Trial:
    def __init__(self, session: ProcessSession, name: str, seed: int | None):
        self.session, self.name, self.seed = session, name, seed
        self.now = 0
        self.current: dict[int, Machine] = {}
        self.capacity: dict[Machine, Resources] = {}
        # Link failures are hidden; the judge allows an observation window.
        self.online: set[Machine] = set()
        self.silence: dict[Machine, int] = {}
        self.demands: dict[int, Demand] = {}
        self.live: dict[int, Run] = {}
        self.success: set[int] = set()
        self.attempts: dict[int, set[int]] = {}
        self.trace: list[dict[str, Any]] = []

    def require(self, condition: Any, reason: str, **detail: Any) -> None:
        if not condition:
            raise Counterexample(reason, {
                "scenario": self.name, "seed": self.seed, "time": self.now,
                "live": {j: {"attempt": r.attempt, "crew": sorted(r.crew), "held": sorted(r.held),
                             "checkpoint": r.checkpoint} for j, r in self.live.items()},
                "trace": self.trace[-24:], **detail,
            })

    def emit(self, kind: str, *args: int) -> None:
        if kind == "join":
            n, epoch, cpu, gpu = args
            if n not in self.current or epoch > self.current[n][1]:
                old = self.current.get(n)
                if old is not None:
                    self.online.discard(old)
                    for run in self.live.values():
                        if old in run.crew:
                            run.broken = True
                            run.held.discard(old)
                self.current[n] = (n, epoch)
                self.capacity[n, epoch] = (cpu, gpu)
                self.online.add((n, epoch))
        elif kind == "submit":
            j, w, cpu, gpu, p = args
            self.demands.setdefault(j, Demand(w, cpu, gpu, p))
        elif kind == "clock":
            (self.now,) = args
        elif kind in ("finished", "released"):
            j, attempt, n, epoch = args
            run = self.live.get(j)
            machine = (n, epoch)
            if run and attempt == run.attempt and machine in run.held:
                if kind == "released":
                    # A valid yield is a physical release, not a candidate declaration.
                    if run.checkpoint is not None:
                        run.held.discard(machine)
                else:
                    run.finished.add(machine)
        command = " ".join(map(str, (kind, *args)))
        line = {"cmd": command, "time": self.now}
        self.trace.append(line)
        # A bridge/toolchain failure is not misreported as a behavioral counterexample.
        response = self.session.call({"cmd": command})
        line["actions"] = response["actions"]
        for action in response["actions"]:
            self.apply(action)

    def apply(self, action: list) -> None:
        kind, j, attempt, *args = action
        run = self.live.get(j)
        d = self.demands.get(j)
        if kind == "launch":
            self.require(d is not None, "launch of an unsubmitted job", action=action)
            self.require(j not in self.success and run is None, "duplicate live or completed job", action=action)
            seen = self.attempts.setdefault(j, set())
            self.require(attempt not in seen, "reused attempt identity", action=action)
            crew = [tuple(m) for m in args[0]]
            self.require(len(crew) == d.width and len({m[0] for m in crew}) == d.width,
                         "non-atomic or non-distinct gang placement", action=action, need=d.width)
            for m in crew:
                self.require(self.current.get(m[0]) == m, "launch on unregistered or stale machine", action=action)
                self.require(m not in self.silence or self.now - self.silence[m] < LOSS_OBSERVATION_WINDOW,
                             "launch on a persistently silent machine", action=action)
                cpu, gpu = self.capacity[m]
                for other, active in self.live.items():
                    if m in active.held:
                        cpu -= self.demands[other].cpu
                        gpu -= self.demands[other].gpu
                self.require(d.cpu <= cpu and d.gpu <= gpu, "physical capacity exceeded before release or fence",
                             action=action, machine=m, free=[cpu, gpu])
            seen.add(attempt)
            self.live[j] = Run(attempt, frozenset(crew), set(crew))
            return
        self.require(run is not None and run.attempt == attempt, "action addressed stale or unknown attempt", action=action)
        if kind == "checkpoint":
            # Retransmitting a stop is harmless but cannot reset physical grace.
            if run.checkpoint is None:
                run.checkpoint = self.now
        elif kind == "fence":
            del self.live[j]
        elif kind == "complete":
            self.require(all(m not in self.silence or self.now - self.silence[m] < LOSS_OBSERVATION_WINDOW
                             for m in run.crew), "success from a persistently disconnected gang", action=action)
            self.require(not run.broken and run.finished == run.crew and run.held == set(run.crew),
                         "success without all current workers finishing", action=action,
                         finished=sorted(run.finished), crew=sorted(run.crew))
            self.success.add(j)
            del self.live[j]
        else:
            raise InvalidCandidate(f"unexpected action in Rust harness: {kind}")

    def isolate(self, m: Machine) -> None:
        self.online.remove(m)
        self.silence[m] = self.now
        self.trace.append({"network_silence": m, "time": self.now})

    def join(self, n: int, cpu: int, gpu: int, incarnation: int = 1) -> Machine:
        self.emit("join", n, incarnation, cpu, gpu)
        return n, incarnation

    def submit(self, j: int, width: int, cpu: int, gpu: int, priority: int = 0) -> None:
        self.emit("submit", j, width, cpu, gpu, priority)

    def report(self, j: int, attempt: int, m: Machine, kind: str = "finished") -> None:
        self.emit(kind, j, attempt, *m)

    def advance(self, n: int = 1, *, rng: random.Random | None = None) -> None:
        # Healthy two-second cadence is below all failure-observation windows,
        # including the small random clock jumps between adjacent deliveries.
        machines = sorted(self.online)
        if rng:
            rng.shuffle(machines)
        for m in machines:
            self.emit("beat", *m, self.now)
        self.emit("clock", self.now + n)

    def until(self, predicate: Callable[[], bool], budget: int, reason: str,
              rng: random.Random | None = None) -> None:
        stop = self.now + budget
        while not predicate() and self.now < stop:
            self.advance(min(stop - self.now, rng.randint(1, 2) if rng else 2), rng=rng)
        self.require(predicate(), reason)

    def running(self, j: int, budget: int = 8) -> Run:
        self.until(lambda: j in self.live, budget, f"feasible job {j} did not start")
        return self.live[j]

    def finish(self, j: int) -> None:
        run = self.live[j]
        for m in sorted(run.crew):
            self.report(j, run.attempt, m)
        self.until(lambda: j in self.success, 8, f"full live crew of {j} did not complete")


def _atomic(t: Trial) -> None:
    t.join(3, 20, 0)
    t.join(8, 2, 9)
    t.join(19, 5, 3)
    t.submit(20, 3, 4, 2)
    t.submit(25, 3, 4, 2)
    t.advance(2)
    t.join(23, 4, 2)
    t.join(54, 4, 2)
    t.until(lambda: bool(t.live), 10, "both gangs waited despite a complete feasible placement")
    first = next(iter(t.live))
    original = t.live[first]
    one = min(original.crew)
    for _ in range(4):
        t.report(first, original.attempt, one)
    t.report(first, original.attempt, (3, 1))  # A real machine outside this crew.
    t.submit(first, 3, 4, 2)
    t.require(first not in t.success, "duplicates counted as a worker quorum")
    t.finish(first)
    t.submit(first, 3, 4, 2)
    second = 25 if first == 20 else 20
    t.running(second)
    t.finish(second)


def _grace(t: Trial, *, stalled: bool = False) -> None:
    t.join(10, 6, 3)
    t.join(20, 6, 3)
    other = t.join(30, 10, 0)
    t.submit(1, 1, 10, 0, -7)
    unrelated = t.running(1)
    t.submit(2, 2, 6, 3, -2)
    victim = t.running(2)
    t.submit(3, 2, 6, 3, 15)
    t.until(lambda: victim.checkpoint is not None, 8, "urgent job got no graceful checkpoint request")
    for _ in range(2):
        t.advance(1)
        t.require(t.live.get(2) is victim and 3 not in t.live,
                  "victim was torn down before a responsive checkpoint could finish")
        t.require(t.live.get(1) is unrelated and unrelated.checkpoint is None, "irrelevant CPU job disrupted")
    a, b = sorted(victim.crew)
    t.report(2, victim.attempt, a, "released")
    t.report(2, victim.attempt, a, "released")
    if not stalled:
        t.require(3 not in t.live and t.live.get(2) is victim,
                  "partial release was treated as a whole gang release")
        t.report(2, victim.attempt, b, "released")
    t.running(3, 24)
    t.require(t.live.get(1) is unrelated and unrelated.checkpoint is None, "irrelevant CPU job disrupted")
    t.report(2, victim.attempt, b, "released")
    t.finish(3)
    again = t.running(2, 18)
    for m in sorted(victim.crew):
        t.report(2, victim.attempt, m)
        t.report(2, victim.attempt, m, "released")
    t.require(t.live.get(2) is again, "stale attempt interfered with a restarted gang")
    t.finish(2)
    t.report(1, unrelated.attempt, other)
    t.until(lambda: 1 in t.success, 8, "independent work did not finish")



def _backfill_during_checkpoint(t: Trial) -> None:
    for n in (12, 18):
        t.join(n, 12, 3)
    t.submit(13, 2, 8, 3, 1)
    victim = t.running(13)
    t.submit(14, 2, 8, 3, 30)
    t.until(lambda: victim.checkpoint is not None, 8, "urgent gang did not begin draining a victim")
    t.submit(15, 2, 4, 0, 1)
    side = t.running(15, 2)
    t.require(t.live.get(13) is victim, "headroom backfill cut short the checkpoint wait")
    for m in sorted(victim.crew):
        t.report(13, victim.attempt, m, "released")
    t.running(14)
    t.require(t.live.get(15) is side and side.checkpoint is None,
              "nonconflicting backfill was disrupted when the urgent gang launched")
    t.finish(15)
    t.finish(14)


def _packed(t: Trial) -> None:
    # Independent jobs share a node only while both dimensions allow it.
    t.join(8, 12, 5)
    t.submit(40, 1, 6, 2)
    left = t.running(40)
    t.submit(41, 1, 3, 2)
    right = t.running(41)
    t.submit(42, 1, 2, 2)
    t.submit(43, 1, 4, 0)
    for _ in range(9):
        t.advance(2)
    t.require(t.live.get(40) is left and t.live.get(41) is right
              and left.checkpoint is None and right.checkpoint is None,
              "responsive equal-priority jobs were disrupted to resolve packing pressure")
    t.finish(41)
    t.running(42)
    t.running(43)
    t.finish(42)
    t.finish(43)
    t.finish(40)


def _fair(t: Trial, rng: random.Random | None = None) -> None:
    # Rotate short jobs so an opportunistic scan never sees all GPUs free.
    ids = rng.sample(range(10, 900), 6) if rng else [10, 11, 12, 13, 14, 15]
    gpu_nodes = ids[:3]
    cpu_nodes = ids[3:]
    cpu, gpu = (rng.randint(5, 11), rng.randint(2, 6)) if rng else (6, 3)
    for n in gpu_nodes:
        t.join(n, cpu, gpu)
    for n in cpu_nodes:
        t.join(n, cpu + 1, 0)
    # The older oversized gang must never head-of-line block the feasible one.
    t.submit(4, 4, cpu, gpu, 30)
    for j in range(50, 53):
        t.submit(j, 1, cpu, gpu)
        t.running(j)
    t.submit(3, 3, cpu, gpu)
    independent = t.now
    for tick in range(21):
        short, side = 100 + tick, 200 + tick
        t.submit(short, 1, cpu, gpu)
        t.submit(side, 1, cpu + 1, 0)
        t.running(side, 6)
        t.finish(side)
        rotations = sorted(j for j in t.live if 50 <= j < 200)
        if rotations:
            t.finish(rng.choice(rotations) if rng else rotations[0])
        if 3 in t.live:
            t.require(t.now - independent <= 50, "feasible large gang exceeded the progress window")
            t.finish(3)
            return
        if rng:
            # Re-deliver a still-waiting large job during the stream.
            t.submit(3, 3, cpu, gpu)
        t.advance(rng.randint(1, 2) if rng else 2, rng=rng)
    t.require(False, "continuous small arrivals starved a feasible large gang")



def _fragmented_stream(t: Trial) -> None:
    # Mere ready-node count is not a strong enough progress measure: every
    # individually small refill can be on a machine that is *already* short.
    for n in [9, 17, 28]:
        t.join(n, 6, 2)
    t.join(32, 7, 0)
    for j in range(40, 46):
        t.submit(j, 1, 3, 1)
        t.running(j)
    t.submit(76, 3, 6, 2)
    for tick in range(27):
        t.submit(100 + tick, 1, 3, 1)
        t.submit(200 + tick, 1, 7, 0)
        t.running(200 + tick)
        t.finish(200 + tick)
        short = sorted(j for j in t.live if j < 200 and j != 76)
        if short:
            t.finish(short[0])
        if 76 in t.live:
            t.finish(76)
            return
        t.advance(2)
    t.require(False, "refilling partially occupied machines starved the gang")


def _partition(t: Trial, rng: random.Random | None = None) -> None:
    nodes = rng.sample(range(1, 1200), 4) if rng else [19, 41, 85, 92]
    cpu, gpu = (rng.randint(5, 11), rng.randint(2, 6)) if rng else (5, 2)
    for n in nodes:
        t.join(n, cpu, gpu)
    t.submit(80, 3, cpu, gpu, 1)
    broken = t.running(80)
    roster = sorted(broken.crew)
    gone = rng.choice(roster) if rng else roster[1]
    survivors = [m for m in roster if m != gone]
    for m in survivors:
        t.report(80, broken.attempt, m)
    delayed_beat = t.now
    t.isolate(gone)
    t.submit(81, 1, cpu, gpu, 2)
    # No crash or topology update is provided; healthy machines keep pulsing.
    # Original stale emissions are replayed after each jump in time.
    for _ in range(16):
        t.advance(rng.randint(2, 4) if rng else 3, rng=rng)
        t.emit("beat", *gone, delayed_beat)
    t.require(80 not in t.success, "partitioned gang falsely completed")
    t.require(t.live.get(80) is not broken, "silent node stranded the rest of an interrupted gang")
    # The independent job may have taken one survivor while the gang recovered.
    if 81 in t.live and gone not in t.live[81].crew:
        t.finish(81)
    t.until(lambda: 80 in t.live and t.live[80] is not broken, 12,
            "silent node stranded the rest of an interrupted gang")
    again = t.live[80]
    t.require(gone not in again.crew, "stale heartbeat returned a partitioned machine to use")
    for m in roster:
        t.report(80, broken.attempt, m)
    t.require(t.live.get(80) is again, "old finish receipts completed or replaced the retry")
    t.finish(80)
    # Exhaust all healthy GPUs: work is impossible until that incarnation rejoins.
    t.submit(82, 4, cpu, gpu, 10)
    t.advance(2, rng=rng)
    new = t.join(gone[0], cpu, gpu, gone[1] + 9)
    t.emit("join", *gone, cpu, gpu)
    t.emit("beat", *gone, delayed_beat)
    gang = t.running(82, 14)
    t.require(new in gang.crew, "new incarnation did not replenish capacity")
    t.finish(82)



def _complementary_losses(t: Trial) -> None:
    for n in [11, 21, 31, 41, 51, 61]:
        t.join(n, 8, 4)
    jobs = [21, 22]
    original = {}
    for j in jobs:
        t.submit(j, 3, 8, 4)
        original[j] = t.running(j)
    for j in jobs:
        t.isolate(min(original[j].crew))
    t.until(lambda: any(j in t.live and t.live[j] is not original[j] for j in jobs), 32,
            "complementary losses left both gangs stuck holding surviving slots")
    for j, run in original.items():
        for m in sorted(run.crew):
            t.report(j, run.attempt, m)
    t.require(not t.success, "old receipts completed a gang after complementary losses")
    first = next(j for j in jobs if j in t.live and t.live[j] is not original[j])
    t.finish(first)
    second = next(j for j in jobs if j != first)
    recovered = t.running(second, 20)
    t.require(recovered is not original[second], "abandoned half-gang never retried")
    t.finish(second)


def _urgent_behind_aged(t: Trial) -> None:
    for n in (11, 12, 13):
        t.join(n, 6, 2)
    t.submit(44, 3, 6, 2, 4)
    incumbent = t.running(44)
    t.submit(45, 3, 6, 2, 4)
    for _ in range(8):
        t.advance(2)
    t.require(t.live.get(44) is incumbent and incumbent.checkpoint is None,
              "merely waiting allowed an equal-priority job to evict live work")
    t.submit(46, 3, 6, 2, 40)
    t.until(lambda: incumbent.checkpoint is not None, 8,
            "an aged waiter shielded live lower-priority work from urgent reclaim")
    t.advance()
    for m in sorted(incumbent.crew):
        t.report(44, incumbent.attempt, m, "released")
    t.running(46, 15)
    t.finish(46)
    t.until(lambda: 44 in t.live or 45 in t.live, 12, "no lower-priority work resumed")
    first = 44 if 44 in t.live else 45
    t.finish(first)
    second = 45 if first == 44 else 44
    t.running(second)
    t.finish(second)


def _replace_live(t: Trial) -> None:
    old = t.join(1, 8, 3)
    peer = t.join(2, 8, 3)
    t.submit(31, 2, 8, 3)
    first = t.running(31)
    t.report(31, first.attempt, peer)
    new = t.join(1, 8, 3, 9)
    for m in [old, peer, old]:
        t.report(31, first.attempt, m)
    again = t.running(31, 14)
    t.require(again is not first and new in again.crew, "new registration stranded a running gang")
    t.finish(31)



def _no_unnecessary_preemption(t: Trial) -> None:
    # Two owners of the same resource dimension: free the needed one only,
    # and don't evict anybody for a gang that the fleet cannot fit at all.
    t.join(21, 10, 6)
    t.join(22, 6, 3)
    t.join(23, 6, 3)
    t.submit(6, 1, 10, 3, -3)
    owner = t.running(6)
    t.submit(7, 3, 6, 3, 99)
    t.until(lambda: owner.checkpoint is not None, 8, "could not reclaim the one bottleneck machine")
    # There is free capacity for a CPU side job, but it cannot share the
    # owner's machine. The planner must not freeze all free machines.
    t.join(24, 8, 0)
    t.submit(8, 1, 8, 0, -2)
    t.running(8)
    t.finish(8)
    for m in sorted(owner.crew):
        t.report(6, owner.attempt, m, "released")
    t.running(7)
    t.finish(7)
    low = t.running(6)
    t.submit(9, 4, 6, 3, 400)
    t.submit(11, 2, 6, 3)
    t.running(11)
    for _ in range(6):
        t.advance(2)
    t.require(t.live.get(6) is low and low.checkpoint is None and 9 not in t.live,
              "impossible urgent gang disrupted healthy work")
    t.finish(11)
    t.finish(6)


def _mixed(t: Trial, rng: random.Random) -> None:
    nodes = rng.sample(range(200, 1000), 7)
    for n in nodes:
        t.join(n, rng.randint(6, 14), rng.randint(1, 5))
    pinned_jobs = [720, 721, 722]
    for index, j in enumerate(pinned_jobs):
        t.submit(j, 1, 2, 1, index - 4)
        t.running(j)
    submissions: list[tuple[int, int, int, int, int]] = []
    awaiting_return: dict[int, tuple[Machine, int, int, int]] = {}
    observed: set[tuple[int, int, Machine]] = set()
    for i in range(92):
        for j, run in sorted(t.live.items()):
            observed.update((j, run.attempt, m) for m in run.crew)
        op = rng.randrange(100)
        if op < 29:
            sub = (1000 + i, rng.randint(1, 4), rng.randint(2, 8), rng.randint(1, 3), rng.randint(-4, 10))
            submissions.append(sub)
            t.submit(*sub)
        elif op < 36 and submissions:
            t.submit(*rng.choice(submissions))
        elif op < 54 and t.live:
            j = rng.choice(sorted(t.live))
            run = t.live[j]
            crew = sorted(run.held & t.online)
            rng.shuffle(crew)
            for m in crew[:rng.randint(1, len(crew))] if crew else []:
                report = "released" if run.checkpoint is not None and rng.randrange(4) else "finished"
                t.report(j, run.attempt, m, report)
                if rng.randrange(4) == 0:
                    t.report(j, run.attempt, m, report)
        elif op < 64 and len(t.online) > 4:
            m = rng.choice(sorted(t.online))
            cpu, gpu = t.capacity[m]
            awaiting_return[m[0]] = (m, t.now, cpu, gpu)
            t.isolate(m)
        elif op < 74 and awaiting_return:
            n = rng.choice(sorted(awaiting_return))
            old, time, cpu, gpu = awaiting_return.pop(n)
            t.join(n, cpu, gpu, old[1] + rng.randint(1, 7))
            t.emit("beat", *old, time)
        elif op < 88 and observed:
            historical = sorted(record for record in observed if record[0] not in t.live
                                or t.live[record[0]].attempt != record[1])
            if historical:
                j, a, m = rng.choice(historical)
                t.report(j, a, m, rng.choice(["finished", "released"]))
        else:
            t.advance(rng.randint(1, 4), rng=rng)
        if i % 5 == 0:
            t.advance(rng.randint(1, 4), rng=rng)
    # A workload-dependent drain is still observable: no private pending set.
    # Three freshly registered, shape-exclusive machines must be usable in
    # spite of queued work, stale statuses and interrupted drain attempts.
    dedicated = {t.join(n, 64, 0) for n in rng.sample(range(2000, 9000), 3)}
    t.submit(900, 3, 64, 0, 80)
    probe = t.running(900, 35)
    t.require(probe.crew == dedicated, "recovery probe could not use independent capacity")
    t.finish(900)
    for n, (old, time, cpu, gpu) in sorted(awaiting_return.items()):
        t.join(n, cpu, gpu, old[1] + 1)
        t.emit("beat", *old, time)

    def fits_fleet(d: Demand) -> bool:
        return sum(cpu >= d.cpu and gpu >= d.gpu for cpu, gpu in (
            t.capacity[m] for m in t.current.values()
        )) >= d.width

    remaining = {job for job, d in t.demands.items() if fits_fleet(d)} - t.success
    # Quiesce arrivals and let the job hosts respond. All fleet-feasible work
    # must drain, regardless of which placements/evictions were chosen above.
    for _ in range(2 * len(remaining) + 14):
        if remaining <= t.success:
            break
        snapshot = sorted(t.live.items())
        rng.shuffle(snapshot)
        for job, run in snapshot:
            if t.live.get(job) is not run:
                continue
            for m in sorted(run.held):
                kind = "finished" if run.checkpoint is None else "released"
                t.report(job, run.attempt, m, kind)
        t.advance(rng.randint(1, 3), rng=rng)
    t.require(remaining <= t.success, "feasible work did not drain after partitions healed",
              pending=sorted(remaining - t.success))


Case = tuple[str, Callable[[Trial], None], int | None]


def _gate(binary: Path, stage: Path, cases: Iterable[Case]) -> dict:
    checks = 0
    for name, run, seed in cases:
        checks += 1
        try:
            with ProcessSession([str(binary)], cwd=stage, call_timeout=10.0) as session:
                run(Trial(session, name, seed))
        except Counterexample as exc:
            return {"passed": False, "checks_run": checks, "failure": str(exc), "counterexample": exc.details}
    return {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}


@register_design_kernel("rs_gang_scheduler")
class GangSchedulerSpec:
    name = "rs_gang_scheduler"

    def evaluate_module(self, candidate_module: Any, *, seed: int = 20261124) -> dict:
        raise InvalidCandidate("gang scheduling requires a Rust workspace")

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        stage = stage.resolve()
        binary = _compile(stage)
        rng = random.Random(seed)
        # Most seeds exercise the full mixed workload; rotate in targeted
        # interleavings with randomized topology, delivery order and time.
        fuzz = (_mixed, _mixed, _mixed, _partition, _fair)
        return {
            "gate1_safety": _gate(binary, stage, [
                ("atomic-width-and-completion", _atomic, None),
                ("grace-before-reuse", _grace, None),
            ]),
            "gate2_usability": _gate(binary, stage, [
                ("multidimensional-shared-capacity", _packed, None),
                ("localized-reclaim", _no_unnecessary_preemption, None),
                ("shared-headroom-during-checkpoint", _backfill_during_checkpoint, None),
                ("urgent-work-behind-aged-waiter", _urgent_behind_aged, None),
                ("short-stream-with-backfill", _fair, None),
                ("fragmented-machine-refill", _fragmented_stream, None),
            ]),
            "gate3_self_healing": _gate(binary, stage, [
                ("stalled-checkpoint", lambda t: _grace(t, stalled=True), None),
                ("silence-and-delayed-messages", _partition, None),
                ("replacement-during-running-gang", _replace_live, None),
                ("complementary-losses", _complementary_losses, None),
            ]),
            "gate4_fuzz_interleaving": _gate(binary, stage, (
                (run.__name__.removeprefix("_"), lambda t, run=run: run(t, random.Random(t.seed)), rng.getrandbits(64))
                for run in (fuzz[i % len(fuzz)] for i in range(FUZZ_SEEDS))
            )),
        }
