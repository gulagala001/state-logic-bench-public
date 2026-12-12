"""Black-box, virtual-time and concurrent checks for the Go drain controller."""

from __future__ import annotations

import random
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels._go_build import _compile_go
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession


@dataclass(frozen=True)
class Limits:
    max_concurrency: int = 2
    max_queue: int = 4
    grace: int = 5


@dataclass(frozen=True)
class Job:
    status: str
    leased: bool = False
    signaled: bool = False


@dataclass(frozen=True)
class Model:
    """An observation oracle: derive occupancy and totals from job histories."""

    limits: Limits
    jobs: tuple[tuple[str, Job], ...] = ()
    queue: tuple[str, ...] = ()
    now: int = 0
    phase: str = "RUNNING"
    deadline: int | None = None
    cutoff: int | None = None

    def snapshot(self) -> dict:
        counts = Counter(job.status for _, job in self.jobs)
        return {"phase": self.phase, **{
            key: counts[key]
            for key in ("queued", "active", "completed", "failed", "canceled", "abandoned")
        }}

    def contexts(self) -> dict:
        return {key: {"done": job.signaled, "err": job.signaled}
                for key, job in self.jobs if job.leased}

    def apply(self, event: dict) -> tuple[Model, dict]:
        op, key = event["op"], event.get("id")
        jobs = dict(self.jobs)
        queue, now, phase = self.queue, self.now, self.phase
        deadline, cutoff = self.deadline, self.cutoff
        reply = {}
        if op == "inspect":
            return self, {"snapshot": self.snapshot()}
        if op == "submit":
            accepted = phase == "RUNNING" and key not in jobs and len(queue) < self.limits.max_queue
            reply["accepted"] = accepted
            if accepted:
                jobs[key] = Job("queued")
                queue += (key,)
        elif op == "claim":
            reply["lease"] = None
            if phase == "RUNNING" and queue and self.snapshot()["active"] < self.limits.max_concurrency:
                key, queue = queue[0], queue[1:]
                jobs[key] = Job("active", leased=True)
                reply["lease"] = key
        elif op == "cancel" and key in jobs:
            job = jobs[key]
            if job.status == "queued":
                jobs[key] = Job("canceled")
                queue = tuple(other for other in queue if other != key)
            elif job.status == "active":
                jobs[key] = replace(job, signaled=True)
        elif op == "report" and key in jobs and jobs[key].status == "active":
            jobs[key] = Job(event["outcome"], leased=True, signaled=True)
        elif op == "clock":
            now = max(now, event["at"])
        elif op in ("drain", "force") and phase in ("RUNNING", "DRAINING"):
            if phase == "RUNNING":
                phase = "DRAINING"
                for queued in queue:
                    jobs[queued] = Job("canceled")
                queue = ()
                if op == "drain":
                    deadline = max(now, event["at"])
            if op == "force" and cutoff is None:
                # Explicit force has its own origin, regardless of drain deadline.
                cutoff = now + self.limits.grace
                jobs = {k: replace(job, signaled=True) if job.status == "active" else job
                        for k, job in jobs.items()}
        if phase == "DRAINING":
            active = [k for k, job in jobs.items() if job.status == "active"]
            if cutoff is None:
                if not active:
                    phase = "STOPPED"
                elif now >= deadline:
                    cutoff = deadline + self.limits.grace
                    for k in active:
                        jobs[k] = replace(jobs[k], signaled=True)
            if cutoff is not None and now >= cutoff:
                for k in active:
                    jobs[k] = Job("abandoned", leased=True, signaled=True)
                phase = "FORCE_STOPPED"
        return Model(self.limits, tuple(sorted(jobs.items())), queue, now, phase, deadline, cutoff), reply


def _same(wanted: Any, actual: Any) -> bool:
    """JSON bools are not integer counts, even though Python equates them."""
    if type(wanted) is not type(actual):
        return False
    if isinstance(wanted, dict):
        return wanted.keys() == actual.keys() and all(_same(v, actual[k]) for k, v in wanted.items())
    if isinstance(wanted, list):
        return len(wanted) == len(actual) and all(_same(a, b) for a, b in zip(wanted, actual))
    return wanted == actual


class Counterexample(Exception):
    pass


class Trial:
    def __init__(self, session: ProcessSession, limits: Limits) -> None:
        self.session = session
        self.states = {Model(limits)}
        self.trace: list[dict] = []
        self.inspections: list[dict] = []

    def call(self, op: str, **fields: Any) -> tuple[dict, dict]:
        request = {"op": op, **fields}
        frame = {"request": request}
        self.trace.append(frame)
        response = self.session.call(request)
        frame["response"] = response
        if response.get("ok") is not True:
            raise Counterexample("bridge did not acknowledge the operation")
        return response, frame

    def _contexts(self) -> None:
        response, frame = self.call("contexts")
        actual = response.get("contexts")
        matches = {state for state in self.states if _same(state.contexts(), actual)}
        if not matches:
            frame["example_expected"] = next(iter(self.states)).contexts()
            raise Counterexample("lease context signal or cleanup differs from the contract")
        self.states = matches

    def step(self, op: str, **fields: Any) -> None:
        event = {"op": op, **fields}
        response, frame = self.call("step", event=event)
        actual = response.get("reply")
        predictions = [state.apply(event) for state in self.states]
        matches = {state for state, wanted in predictions if _same(wanted, actual)}
        if not matches:
            frame["example_expected"] = predictions[0][1]
            raise Counterexample(f"unexpected {op} reply")
        self.states = matches
        if op == "inspect":
            self.inspections.append(actual["snapshot"])
        self._contexts()

    def check_retained_snapshots(self) -> None:
        response, frame = self.call("snapshots")
        if not _same(self.inspections, response.get("snapshots")):
            frame["example_expected"] = self.inspections
            raise Counterexample("a previously returned snapshot changed")

    def batch(self, *events: dict) -> None:
        response, _ = self.call("batch", events=list(events))
        replies, spans = response.get("replies"), response.get("spans")
        n = len(events)
        if (not isinstance(replies, list) or len(replies) != n or
                not isinstance(spans, list) or len(spans) != n or any(
                    not isinstance(span, list) or len(span) != 2 or
                    any(type(stamp) is not int for stamp in span) or span[0] >= span[1]
                    for span in spans
                ) or len({stamp for span in spans for stamp in span}) != 2 * n):
            raise Counterexample("invalid concurrent operation history")
        # The harness observes call boundaries, not lock acquisition. Restrict
        # only non-overlapping pairs and let observable results prune the orders.
        predecessors = [sum(1 << j for j in range(n) if spans[j][1] < spans[i][0]) for i in range(n)]
        frontier = {(0, state) for state in self.states}
        for _ in events:
            successors = set()
            for mask, state in frontier:
                for i, event in enumerate(events):
                    if mask & (1 << i) or predecessors[i] & ~mask:
                        continue
                    after, expected = state.apply(event)
                    if _same(expected, replies[i]):
                        successors.add((mask | (1 << i), after))
            frontier = successors
        if not frontier:
            raise Counterexample("concurrent history has no legal linearization")
        self.states = {state for _, state in frontier}
        self._contexts()
        self.step("inspect")


def _no_post_drain(t: Trial) -> None:
    t.step("submit", id="worker")
    t.step("claim")
    t.step("submit", id="buffered")
    t.step("report", id="buffered", outcome="completed")  # No execution lease.
    t.step("drain", at=15)
    t.step("submit", id="too late")
    t.step("claim")
    t.step("inspect")
    t.step("drain", at=0)  # Must not shorten the original deadline.
    t.step("clock", at=14)
    t.step("report", id="worker", outcome="completed")
    t.step("inspect")
    t.step("force")  # Already gracefully stopped.
    t.step("report", id="worker", outcome="failed")
    t.step("submit", id="after stop")
    t.step("clock", at=50)
    t.step("inspect")
    t.check_retained_snapshots()


def _empty_drain(t: Trial) -> None:
    t.step("submit", id="never starts")
    t.step("drain", at=0)
    t.step("inspect")
    t.step("cancel", id="never starts")
    t.step("report", id="missing", outcome="completed")
    t.step("inspect")


def _capacity_and_recovery(t: Trial) -> None:
    for key in ("api:1", "api:2", "drop", "pending", "retry"):
        t.step("submit", id=key)  # Fifth overflows; it may retry later.
    t.step("submit", id="api:2")
    t.step("inspect")
    for _ in range(3):
        t.step("claim")  # Last one has no execution slot.
    t.step("submit", id="api:1")
    t.step("cancel", id="drop")
    t.step("cancel", id="drop")
    t.step("submit", id="retry")
    t.step("cancel", id="api:1")
    t.step("cancel", id="api:1")
    t.step("claim")  # A signal is not a released slot.
    t.step("inspect")
    t.step("report", id="api:2", outcome="failed")
    t.step("claim")  # pending, never drop
    t.step("report", id="api:1", outcome="canceled")
    t.step("claim")  # retry
    t.step("report", id="api:1", outcome="canceled")
    t.step("report", id="pending", outcome="completed")
    t.step("report", id="retry", outcome="failed")
    t.step("inspect")
    t.step("submit", id="next rollout")
    t.step("claim")
    t.step("report", id="next rollout", outcome="completed")
    t.step("inspect")


def _deadline_and_late_reports(t: Trial) -> None:
    for key in ("graceful", "stuck", "also stuck", "queued"):
        t.step("submit", id=key)
    for _ in range(3):
        t.step("claim")
    t.step("clock", at=9)
    t.step("drain", at=20)
    t.step("drain", at=99)  # Cannot extend the service deadline.
    t.step("clock", at=19)
    t.step("inspect")
    t.step("clock", at=20)
    t.step("inspect")
    t.step("report", id="graceful", outcome="canceled")
    t.step("clock", at=24)
    t.step("force")  # Must not restart grace after escalation.
    t.step("clock", at=3)
    t.step("inspect")
    t.step("clock", at=25)
    t.step("inspect")
    t.step("report", id="stuck", outcome="completed")
    t.step("report", id="stuck", outcome="completed")
    t.step("report", id="also stuck", outcome="failed")
    t.step("inspect")
    t.step("drain", at=400)
    t.step("submit", id="after force")
    t.step("inspect")


def _jump_over_grace(t: Trial) -> None:
    t.step("submit", id="unresponsive")
    t.step("claim")
    at = 1 << 55
    t.step("drain", at=at)
    t.step("clock", at=at + 80)
    t.step("inspect")


def _force_preempts_drain(t: Trial) -> None:
    t.step("submit", id="cooperative")
    t.step("claim")
    t.step("drain", at=90)
    t.step("clock", at=12)
    t.step("force")
    t.step("report", id="cooperative", outcome="failed")
    t.step("inspect")  # Even the last reply during grace does not undo force.
    t.step("clock", at=16)
    t.step("inspect")
    t.step("clock", at=17)
    t.step("inspect")


def _past_deadline(t: Trial) -> None:
    t.step("submit", id="past deadline")
    t.step("claim")
    t.step("clock", at=60)
    t.step("drain", at=10)
    t.step("inspect")
    t.step("clock", at=65)
    t.step("inspect")


def _force_without_drain(t: Trial) -> None:
    t.step("submit", id="active")
    t.step("claim")
    t.step("submit", id="waiting")
    t.step("force")
    t.step("inspect")
    t.step("claim")
    t.step("submit", id="late")
    t.step("report", id="active", outcome="completed")
    t.step("inspect")


def _event(op: str, **fields: Any) -> dict:
    return {"op": op, **fields}


def _interleave(t: Trial, rng: random.Random, limits: Limits) -> None:
    prefix = f"pool-{rng.getrandbits(32):08x}"
    duplicate = f"{prefix}/redelivery"
    t.batch(_event("submit", id=duplicate), _event("submit", id=duplicate), _event("inspect"))
    t.step("claim")
    t.batch(_event("cancel", id=duplicate), _event("report", id=duplicate, outcome="completed"),
            _event("report", id=duplicate, outcome="completed"), _event("inspect"))
    # A redelivery may race with another worker asking for work, but it must
    # not resurrect the settled ID in any linearization.
    t.batch(_event("submit", id=duplicate), _event("claim"), _event("inspect"))

    keys = [f"{prefix}/{i}/λ" for i in range(16)]
    for offset in range(0, len(keys), 4):
        t.batch(*(_event("submit", id=key) for key in keys[offset:offset + 4]), _event("claim"))
    for _ in range(12):
        events = []
        for op in rng.choices(("submit", "claim", "cancel", "report", "inspect"), k=rng.randint(2, 5)):
            fields = {"id": rng.choice(keys)} if op in ("submit", "cancel", "report") else {}
            if op == "report":
                fields["outcome"] = rng.choice(("completed", "failed", "canceled"))
            events.append(_event(op, **fields))
        t.batch(*events)

    # Pin enough work to force real choices at the drain barrier. Existing
    # leases (if any) are equally valid contenders for the final slot.
    for i in range(limits.max_concurrency):
        t.step("submit", id=f"{prefix}/tail/{i}")
        t.step("claim")
    in_flight = sorted({key for state in t.states for key, job in state.jobs if job.status == "active"})
    first = rng.choice(in_flight)
    # When two slots are occupied, leave a different lease to race the cutoff.
    second = rng.choice([key for key in in_flight if key != first] or in_flight)
    deadline = rng.randint(7, 60)
    t.batch(_event("submit", id=f"{prefix}/barrier"), _event("drain", at=deadline),
            _event("claim"), _event("inspect"), _event("cancel", id=rng.choice(keys)))
    t.step("submit", id=f"{prefix}/behind-barrier")
    t.batch(_event("clock", at=deadline), _event("inspect"), _event("force"),
            _event("report", id=first, outcome="failed"))
    t.batch(_event("clock", at=deadline + limits.grace + 1), _event("clock", at=deadline - 1),
            _event("report", id=second, outcome="completed"), _event("inspect"))
    t.step("force")
    t.step("claim")
    t.step("inspect")


@dataclass(frozen=True)
class Case:
    name: str
    run: Callable[[Trial], None]
    limits: Limits = Limits()
    seed: int | None = None


def _sample_cases(seed: int) -> Iterable[Case]:
    rng = random.Random(seed)
    for _ in range(24):
        trial_seed = rng.getrandbits(64)
        limits = Limits(rng.randint(1, 4), rng.randint(1, 6), rng.randint(0, 8))
        yield Case("concurrent-interleaving", lambda t, s=trial_seed, c=limits: _interleave(t, random.Random(s), c),
                   limits, trial_seed)


def _gate(binary: Path, stage: Path, cases: Iterable[Case]) -> dict:
    checks = 0
    for case in cases:
        checks += 1
        trace: list[dict] = []
        try:
            with ProcessSession([str(binary)], cwd=stage, call_timeout=10.0) as session:
                trial = Trial(session, case.limits)
                trace = trial.trace
                trial.call("init", config=asdict(case.limits))
                case.run(trial)
        except (Counterexample, InvalidCandidate, ProcessKernelError, TimeoutError) as exc:
            if not trace:
                raise  # A launch failure is infrastructure, not a counterexample.
            return {"passed": False, "checks_run": checks, "failure": str(exc), "counterexample": {
                "scenario": case.name, "seed": case.seed, "config": asdict(case.limits), "trace": trace,
            }}
    return {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}


def _compile(stage: Path, binary: Path) -> None:
    _compile_go(stage, binary, InvalidCandidate)


@register_design_kernel("go_graceful_worker_drain")
class GracefulWorkerDrainSpec:
    name = "go_graceful_worker_drain"

    def evaluate_module(self, candidate_module: Any, *, seed: int = 20261124) -> dict:
        raise InvalidCandidate("graceful worker drain requires a Go workspace")

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        with tempfile.TemporaryDirectory(prefix="go-drain-build-", dir=stage) as temp:
            binary = Path(temp) / "controller"
            _compile(stage, binary)
            return {
                "gate1_safety": _gate(binary, stage, (
                    Case("closed-admission", _no_post_drain), Case("empty-in-flight", _empty_drain),
                )),
                "gate2_usability": _gate(binary, stage, (Case("capacity-and-recovery", _capacity_and_recovery),)),
                "gate3_self_healing": _gate(binary, stage, (
                    Case("deadline-and-late-reports", _deadline_and_late_reports, Limits(3, 4)),
                    Case("jump-over-grace", _jump_over_grace),
                    Case("force-preempts-drain", _force_preempts_drain),
                    Case("past-deadline", _past_deadline),
                    Case("direct-force-zero-grace", _force_without_drain, Limits(grace=0)),
                )),
                "gate4_fuzz_interleaving": _gate(binary, stage, _sample_cases(seed)),
            }
