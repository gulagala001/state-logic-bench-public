"""Drive real worker faults; judge only desk replies, process lifetimes and ledger rows.

The release operation opens a transport barrier for one process, including a
frame it sent before it was killed. No action fabricates a worker or a result.
"""

from __future__ import annotations

import random
import shutil
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels._go_build import _compile_go
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession


# evaluate_workspace is not passed the outer deadline. Use the task's 60s
# wall budget, less headroom for runner startup, process teardown and reporting.
_TASK_WALL_SECONDS = 60.0  # task.json
_RUNNER_HEADROOM = 4.0


def _compile_observed(stage: Path, binary: Path) -> None:
    # Observe the actual clock at LastBeat under the harness's world lock.
    # A late Python poll is not evidence of a late worker heartbeat. Keep
    # the frozen harness, candidate and public ports byte-for-byte intact.
    build = binary.parent
    for name in ("contract.go", "go.mod", "solution.go"):
        shutil.copyfile(stage / name, build / name)
    harness = (stage / "harness_main.go").read_text(encoding="utf-8")
    probes = {
        "type benchObservation struct {": """type benchObservation struct {
    ReadGap time.Duration `json:"expired_read_ns,omitempty"`""",
        "return a.beat": """
    if !a.killed && !a.hung && !a.Delivered && !a.Reaped {
        if gap := time.Since(a.beat); gap >= a.world.SilenceLimit() {
            a.ReadGap = gap
        }
    }
    return a.beat""",
    }
    for anchor, probe in probes.items():
        if harness.count(anchor) != 1:
            raise RuntimeError("lease harness no longer matches the heartbeat observation points")
        harness = harness.replace(anchor, probe)
    (build / "harness_main.go").write_text(harness, encoding="utf-8")
    _compile_go(build, binary, InvalidCandidate)


class Violation(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def check(ok: bool, code: str, message: str) -> None:
    if not ok:
        raise Violation(code, message)


def action(kind: str, job: str, n: int = 1) -> dict:
    return {"kind": kind, "job": job, "n": n}


def workers(view: dict, job: str) -> list[dict]:
    return [a for a in view["attempts"] if a["job"] == job]


def pending(view: dict, job: str, n: int) -> bool:
    return any(a["n"] == n and a["pending"] and not a["reaped"] for a in workers(view, job))


class Desk:
    def __init__(self, session: ProcessSession, deadline: float):
        self.session = session
        self.deadline = deadline
        self.trace: list[dict] = []
        self.last: dict = {}
        self.faults: set[tuple[str, int]] = set()

    def _call(self, req: dict) -> dict:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Task wall budget exhausted")
        return self.session.call(req, timeout=remaining)

    def init(self, *hold: str, ms: dict | None = None) -> None:
        req = {"op": "init", "hold": hold, "ms": ms or {}}
        self.trace.append(req)
        self.silence = self._call(req)["silence_ms"] / 1000

    def batch(self, *actions: dict) -> list[bool]:
        req = {"op": "batch", "actions": actions}
        self.trace.append(req)
        results = self._call(req)["results"]
        self.trace[-1] = {**req, "results": results}
        for a, ok in zip(actions, results, strict=True):
            if a["kind"] != "cancel":
                check(ok, "missing_target", f"could not apply {a}")
            if a["kind"] in ("hang", "kill"):
                self.faults.add((a["job"], a["n"]))
        return results

    def view(self, *jobs: str, op: str = "view", awaiting: tuple[tuple[str, int], ...] = ()) -> dict:
        v = self.last = self._call({"op": op, "jobs": jobs})
        counts = Counter(row["job"] for row in v["ledger"])
        check(all(n == 1 for n in counts.values()), "duplicate_effect", "ledger contains repeated job IDs")
        seen: dict[str, set[int]] = {}
        for a in v["attempts"]:
            j, e = a["job"], a["epoch"]
            leases = seen.setdefault(j, set())
            check(e > 0 and not a["collision"], "shared_lease", f"invalid or shared worker lease for {j}")
            check(e not in leases, "stale_authority", f"reused worker lease for {j}")
            leases.add(e)
        # A delayed beat on one job does not excuse another job never
        # starting. Give every requested launch its full progress budget.
        if any(len(seen.get(job, ())) < n for job, n in awaiting):
            return v
        for a in v["attempts"]:
            j, n = a["job"], a["n"]
            if a.get("expired_read_ns") and len(seen[j]) > n and (j, n) not in self.faults:
                # A replacement was allowed by the public contract. The
                # intended healthy-worker scenario was not exercised. Do
                # not score a failure, silently retry or award a pass.
                raise RuntimeError(
                    f"Unexpected worker silence before replacement: {j} attempt {n}, "
                    f"observed {a['expired_read_ns']} ns, limit {self.silence * 1000:g} ms"
                )
        return v

    def until(self, jobs: tuple[str, ...], condition: Callable[[dict], bool], why: str,
              *, awaiting: tuple[tuple[str, int], ...] = ()) -> dict:
        # Observe IPC/exit/append facts within the remaining task budget, not
        # an assumed OS launch time or a required watchdog polling interval.
        interval = 0.004
        while time.monotonic() < self.deadline:
            try:
                v = self.view(*jobs, awaiting=awaiting)
            except TimeoutError as exc:
                raise Violation("progress", why) from exc
            if condition(v):
                return v
            time.sleep(max(0.0, min(interval, self.deadline - time.monotonic())))
            interval = min(0.05, interval * 2)
        raise Violation("progress", why)

    def await_pending(self, *targets: tuple[str, int]) -> dict:
        # Until a real frame arrives, poll the physical transport ONLY. Calling
        # State here could let a desk replace its watchdog with an operator poll.
        self.until((), lambda v: all(pending(v, j, n) for j, n in targets),
                   f"did not observe concurrent live workers with output in transit: {targets}", awaiting=targets)
        v = self.view(*(j for j, _ in targets))
        for j, n in targets:
            a = workers(v, j)[n - 1]
            check(pending(v, j, n) and a["ready"] and a["pid"] > 0 and v["states"][j] == "active", "not_active", j)
        return v

    def settled(self, **outcomes: str) -> dict:
        def matches(v: dict) -> bool:
            landed = {r["job"] for r in v["ledger"]}
            for j, expected in outcomes.items():
                state = v["states"][j]
                if state in ("completed", "canceled"):
                    check(state == expected and (j in landed) == (expected == "completed"),
                          "wrong_settlement", f"state and ledger disagree with {expected} for {j}")
            return all(v["states"][j] == expected for j, expected in outcomes.items())

        return self.until(tuple(outcomes), matches, f"desk and ledger did not settle to {outcomes}")

    def close(self) -> None:
        self.trace.append({"op": "close"})
        v = self.view(op="close")  # before harness emergency cleanup, not after EOF
        check(all(a["reaped"] for a in v["attempts"]), "orphan", "Close returned without reaping workers")
        check(not any(v["fences"].values()), "shutdown_fence", "shutdown left a writable lease")
        held = [action("release", a["job"], a["n"]) for a in v["attempts"] if a["pending"]]
        if held:
            self.batch(*held)
            check(self.view()["ledger"] == v["ledger"], "post_shutdown_write", "in-flight write landed after shutdown")


def _duplicate(d: Desk) -> None:
    j = "ship-pager"
    d.init(j)
    check(d.view(j)["states"][j] == "unknown", "invented_job", j)
    d.batch(*[action("submit", j)] * 6)
    d.await_pending((j, 1))
    d.batch(action("release", j))
    d.settled(**{j: "completed"})
    check(not d.batch(action("cancel", j), *[action("submit", j)] * 3)[0], "undid_result", j)
    v = d.settled(**{j: "completed"})
    check(len(v["attempts"]) == 1, "duplicate_execution", j)


def _withdraw(d: Desk) -> None:
    j = "recall"
    d.init(j)
    d.batch(action("submit", j))
    d.await_pending((j, 1))
    results = d.batch(*[action("cancel", j)] * 3, action("submit", j))
    check(sum(results[:3]) == 1, "lost_cancel", "exactly one caller must successfully withdraw active work")
    d.batch(action("release", j), action("submit", j))
    v = d.view(j)
    a = workers(v, j)[0]
    check(a["delivered"] and not a["accepted"], "revoked_write", "withdrawn worker output reached ledger")
    v = d.settled(**{j: "canceled"})
    check(len(v["attempts"]) == 1, "resurrected", j)


def _shutdown(d: Desk, *jobs: str) -> None:
    d.init(*jobs)
    d.batch(*(action("submit", j) for j in jobs))
    # Close runs while all of these workers have frames in transit.
    d.await_pending(*((j, 1) for j in jobs))


def _parallel(d: Desk) -> None:
    slow, fast = "slow-desk", "fast-desk"
    d.init(slow, fast)
    d.batch(action("submit", slow))
    d.await_pending((slow, 1))
    d.batch(action("submit", fast), action("submit", slow))
    v = d.await_pending((slow, 1), (fast, 1))
    check(len({a["pid"] for a in v["attempts"] if not a["reaped"]}) >= 2, "not_parallel", fast)
    d.batch(action("release", fast))
    d.settled(**{fast: "completed"})
    # Exceed a real lease interval. Delivery delay isn't a hang while beats arrive.
    time.sleep(d.silence * 1.4)
    v = d.view(slow)
    check(len(workers(v, slow)) == 1 and pending(v, slow, 1) and v["states"][slow] == "active",
          "starved_healthy", "healthy slow incident lost its worker")
    check(d.batch(action("cancel", slow))[0], "lost_cancel", slow)
    d.batch(action("release", slow), action("submit", "next-call"))
    d.settled(**{slow: "canceled", fast: "completed", "next-call": "completed"})


def _recover(d: Desk, fault: str) -> None:
    j = "restore-service"
    d.init(j)
    d.batch(action("submit", j))
    d.await_pending((j, 1))
    d.batch(action(fault, j))
    d.await_pending((j, 2))
    # Exercise a stale frame *during* replacement and *after* its commit.
    for n in ((1, 2) if fault == "kill" else (2, 1)):
        d.batch(action("release", j, n))
        v = d.view(j)
        a = workers(v, j)[n - 1]
        check(a["delivered"] and a["accepted"] == (n == 2), "wrong_writer", f"{fault} attempt {n}")
    v = d.settled(**{j: "completed"})
    check(len(v["attempts"]) == 2 and v["ledger"][0]["n"] == 2, "bad_recovery", j)


def _repeated_recovery(d: Desk) -> None:
    healthy, job = "live-incident", "repeated-faults"
    d.init(healthy, job)
    d.batch(action("submit", healthy), action("submit", job))
    v = d.await_pending((healthy, 1), (job, 1))
    original = workers(v, healthy)[0]["pid"]
    held_since = time.monotonic()

    d.batch(action("kill", job, 1))
    d.await_pending((job, 2))
    d.batch(action("hang", job, 2))
    d.await_pending((job, 3))
    d.batch(action("release", job, 1), action("release", job, 2))
    v = d.view()
    check(all(a["delivered"] and not a["accepted"] for a in workers(v, job)[:2]),
          "zombie_write", "output from either failed worker could still publish")
    d.batch(action("release", job, 3))
    v = d.settled(**{job: "completed"})
    check(len(workers(v, job)) == 3 and {(r["job"], r["n"]) for r in v["ledger"]} == {(job, 3)},
          "bad_recovery", "the third attempt must be the only writer so far")

    # Keep the transport blocked through both faults and long enough to catch
    # an absolute worker-age limit being mistaken for heartbeat silence.
    time.sleep(max(0.0, held_since + 1.25 - time.monotonic()))
    v = d.view(healthy)
    survivors = workers(v, healthy)
    check(len(survivors) == 1 and survivors[0]["pid"] == original and pending(v, healthy, 1)
          and v["states"][healthy] == "active", "starved_healthy", "healthy worker did not survive peer recovery")
    d.batch(action("release", healthy))
    v = d.settled(**{healthy: "completed", job: "completed"})
    check(len(workers(v, healthy)) == 1 and {(r["job"], r["n"]) for r in v["ledger"]} == {(job, 3), (healthy, 1)},
          "wrong_writer", "the original healthy worker did not finish its incident")


def _pending_replacement(d: Desk, j: str) -> None:
    d.init(j)
    d.batch(action("submit", j))
    d.await_pending((j, 1))
    d.batch(action("kill", j, 1))
    d.await_pending((j, 2))


def _withdraw_replacement(d: Desk) -> None:
    j = "recall-after-crash"
    _pending_replacement(d, j)
    # Neither frame can reach the ledger until the cancellation has returned.
    check(d.batch(action("cancel", j))[0], "lost_cancel", "could not withdraw active replacement work")
    d.batch(action("release", j, 1), action("release", j, 2))
    v = d.settled(**{j: "canceled"})
    attempts = workers(v, j)
    check(len(attempts) == 2 and all(a["delivered"] and not a["accepted"] for a in attempts) and not v["ledger"],
          "revoked_write", "withdrawn incident wrote to the ledger or was restarted")


def _mixed(d: Desk, seed: int) -> None:
    r = random.Random(seed)
    a, b, healthy = [f"case-{i}" for i in r.sample(range(10000), 3)]
    def shuffled(*ops: dict) -> list[dict]:
        seq = list(ops)
        r.shuffle(seq)
        return seq

    d.init(a, b, ms={j: r.randint(5, 25) for j in (a, b, healthy)})
    d.batch(*shuffled(*[action("submit", a)] * r.randint(1, 4), *[action("submit", b)] * r.randint(1, 4)))
    d.await_pending((a, 1), (b, 1))
    faults = r.sample(["kill", "hang"], 2)
    d.batch(*shuffled(action(faults[0], a), action(faults[1], b), action("submit", a), action("submit", healthy)))
    d.await_pending((a, 2), (b, 2))
    # Vary which stale packets arrive before/during/after the two replacements' writes.
    phases: list[list[dict]] = [[], [], []]
    for j in (a, b):
        phases[r.randrange(3)].append(action("release", j, 1))
    if phases[0]:
        d.batch(*phases[0])
    race = shuffled(action("release", a, 2), action("release", b, 2), action("cancel", b),
                    action("submit", b), action("submit", healthy), *phases[1])
    results = d.batch(*race)
    withdrawn = results[race.index(action("cancel", b))]
    d.batch(*shuffled(action("submit", b), *phases[2]))
    v = d.settled(**{a: "completed", b: "canceled" if withdrawn else "completed", healthy: "completed"})
    check({(row["job"], row["n"]) for row in v["ledger"]} ==
          ({(a, 2), (healthy, 1)} if withdrawn else {(a, 2), (b, 2), (healthy, 1)}),
          "race_effect", "ledger disagrees with replacement leases or cancellation receipt")
    for j in (a, b):
        old, *later = workers(v, j)
        check(len(later) == 1 and old["delivered"] and not old["accepted"], "zombie_write", j)


Case = tuple[str, Callable[[Desk], None], int | None]


def _gate(binary: Path, stage: Path, deadline: float, cases: Iterable[Case]) -> dict:
    count = 0
    for scenario, run, seed in cases:
        if time.monotonic() >= deadline:
            return {"passed": False, "checks_run": count, "failure": None, "counterexample": None}
        count += 1
        with ProcessSession([str(binary)], cwd=stage) as session:
            d = Desk(session, deadline)
            try:
                run(d)
                d.close()
            except (Violation, ProcessKernelError, InvalidCandidate, TimeoutError) as exc:
                return {"passed": False, "checks_run": count, "failure": str(exc), "counterexample": {
                    "scenario": scenario, "seed": seed, "trace": d.trace, "last_view": d.last,
                    "code": exc.code if isinstance(exc, Violation) else "bridge_failure",
                }}
    return {"passed": True, "checks_run": count, "failure": None, "counterexample": None}


@register_design_kernel("v3_go_multiproc_lease_coordinator")
class MultiprocessLeaseSpec:
    name = "v3_go_multiproc_lease_coordinator"
    verifier_revision = 3

    def evaluate_module(self, candidate_module: object, *, seed: int = 20261124) -> dict:
        raise InvalidCandidate("multiprocess lease coordinator requires a Go workspace")

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        deadline = time.monotonic() + _TASK_WALL_SECONDS - _RUNNER_HEADROOM
        samples = random.Random(seed).sample(range(1 << 32), 8)
        with tempfile.TemporaryDirectory(prefix="b30-worker-build-") as tmp:
            binary = Path(tmp) / "desk"
            _compile_observed(stage, binary)
            if time.monotonic() >= deadline:
                raise TimeoutError("Task wall budget exhausted during Go build")
            return {
                "gate1_safety": _gate(binary, stage, deadline, [
                    ("duplicate", _duplicate, None), ("withdraw", _withdraw, None),
                    ("shutdown", lambda d: _shutdown(d, "open-at-shutdown"), None),
                ]),
                "gate2_usability": _gate(binary, stage, deadline, [
                    ("independent-incidents", _parallel, None),
                    ("parallel-shutdown", lambda d: _shutdown(d, "incident-a", "incident-b"), None),
                ]),
                "gate3_self_healing": _gate(binary, stage, deadline, [
                    ("kill", lambda d: _recover(d, "kill"), None),
                    ("hang", lambda d: _recover(d, "hang"), None),
                    ("repeated-faults", _repeated_recovery, None),
                    ("withdraw-replacement", _withdraw_replacement, None),
                    ("shutdown-replacement", lambda d: _pending_replacement(d, "close-after-crash"), None),
                ]),
                "gate4_fuzz_interleaving": _gate(binary, stage, deadline, (
                    ("mixed-incidents", lambda d, s=s: _mixed(d, s), s) for s in samples
                )),
            }
