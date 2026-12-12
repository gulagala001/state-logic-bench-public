"""Physical worker host and scenario oracles for the TypeScript tree arbiter.

The host owns leases, spend, tool permissions and callback delivery. It never
looks at candidate state or chooses the candidate's timeout/admission policy.
"""

from __future__ import annotations

import random
import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession

_FUZZ_CASES = 24
_ADMISSION_WINDOW = 6  # observation window, not an algorithmic timeout


class _Violation(AssertionError):
    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


def _check(condition: Any, code: str, message: str, **details: Any) -> None:
    if not condition:
        raise _Violation(code, message, **details)


@dataclass
class _Goal:
    id: str
    deadline: int
    revision: int = 0
    root: dict = field(default_factory=dict)
    cancelled: bool = False


@dataclass
class _Approval:
    decision: bool | None = None
    replied: bool = False


@dataclass
class _Worker:
    goal: str
    revision: int
    parent: str | None
    work: dict
    approvals: dict[str, _Approval] = field(default_factory=dict)
    # Binding received delegations to physical launches is not a scheduler.
    demands: dict[str, dict] = field(default_factory=dict)
    live: bool = True
    invalid_branch: bool = False
    output: str | None = None


class _Host:
    def __init__(self, session: ProcessSession, *, slots: int, credits: int, seed: int,
                 scenario_budgets: tuple[int, ...] = ()) -> None:
        self.session = session
        self.slots, self.credits = slots, credits
        self.rng = random.Random(seed)
        self._handle_rng = random.Random(seed ^ 0xA671)
        self.scenario_budgets = scenario_budgets
        self.scenario_seed = seed
        self.now = 0
        self.spent = 0
        self.goals: dict[str, _Goal] = {}
        self.workers: dict[str, _Worker] = {}
        self.launches: dict[tuple, str] = {}
        self.reports: dict[str, dict] = {}
        self.trace: deque[dict] = deque(maxlen=70)

    def start(self) -> None:
        self._call({"start": {"slots": self.slots, "credits": self.credits}})

    def _call(self, message: dict) -> None:
        self.trace.append(message)
        # All callbacks in one step share a wall-clock bridge deadline. This is
        # distinct from the purely virtual time of the workload.
        deadline = time.monotonic() + 4
        try:
            response = self.session.call(message, timeout=deadline - time.monotonic())
            while "effect" in response:
                self.trace.append(response)
                value = self._effect(response)
                response = self.session.call({"value": value}, timeout=deadline - time.monotonic())
        except ProcessKernelError as exc:
            raise _Violation("candidate_error", f"arbiter raised an error: {exc}") from exc
        if response != {"ok": True}:
            raise InvalidCandidate("malformed TypeScript harness response")

    def event(self, kind: str, **fields: Any) -> None:
        self._call({"event": {"kind": kind, **fields}})

    def _effect(self, response: dict) -> Any:
        methods = {"spawn": (self._spawn, 2), "stop": (self._stop, 1),
                   "respond_approval": (self._respond, 3), "reply_user": (self._reply, 2)}
        effect, args = response.get("effect"), response.get("args")
        if not isinstance(effect, str) or effect not in methods or not isinstance(args, list):
            raise InvalidCandidate("invalid world effect")
        method, arity = methods[effect]
        if len(args) != arity:
            raise InvalidCandidate(f"wrong arity for {effect}")
        return method(*args)

    def _spawn(self, owner: dict, work: dict) -> str:
        if (not isinstance(owner, dict) or len(owner) != 1
                or next(iter(owner)) not in {"goal", "worker"}
                or not all(isinstance(v, str) for v in owner.values())
                or not isinstance(work, dict) or not isinstance(work.get("id"), str)
                or type(work.get("budget")) is not int or work["budget"] <= 0):
            raise InvalidCandidate("spawn expects a physical owner and a Work offer")
        parent = owner.get("worker")
        if parent is None:
            goal_id = owner["goal"]
            _check(goal_id in self.goals, "unrequested_spawn", "spawned an unknown goal", owner=owner)
            goal = self.goals[goal_id]
            revision = goal.revision
            demand = goal.root
        else:
            ancestor = self.workers.get(parent)
            _check(ancestor is not None, "unrequested_spawn", "spawned under an unknown worker", owner=owner)
            goal = self.goals[ancestor.goal]
            revision = ancestor.revision
            _check(not ancestor.invalid_branch, "ghost_branch", "spawned under a revoked branch", owner=owner)
            demand = ancestor.demands.get(work["id"])
        _check(not goal.cancelled and self.now < goal.deadline and revision == goal.revision
               and goal.id not in self.reports,
               "ghost_branch", "spawned work for a cancelled, obsolete or expired goal", owner=owner)
        _check(work == demand, "unrequested_spawn", "spawn did not match the submitted work", work=work)
        key = (goal.id, revision, parent, work["id"])
        _check(key not in self.launches, "duplicate_work", "duplicate progress launched the same work twice", work=work)
        live = [worker for worker in self.workers.values() if worker.live]
        _check(len(live) < self.slots, "slot_overcommit", "spawn exceeded outstanding slot quota")
        reserved = sum(worker.work["budget"] for worker in live)
        _check(self.spent + reserved + work["budget"] <= self.credits,
               "budget_overcommit", "spawn exceeded the shared credit budget",
               spent=self.spent, reserved=reserved, requested=work["budget"], credits=self.credits)
        handle = f"w-{self._handle_rng.getrandbits(64):016x}-{len(self.workers)}"
        self.workers[handle] = _Worker(goal.id, revision, parent, work)
        self.launches[key] = handle
        return handle

    def _stop(self, handle: str) -> int:
        if not isinstance(handle, str):
            raise InvalidCandidate("stop expects a physical worker handle")
        worker = self.workers.get(handle)
        _check(worker is not None and worker.live, "duplicate_stop", "stopped a worker no longer running", worker=handle)
        # The worker host knows actual spend; the controller must use the
        # receipt, not assume a stop returns the entire reservation for reuse.
        spend = (worker.work["budget"] + 1) // 2
        self.spent += spend
        worker.live = False
        worker.invalid_branch = True
        return spend

    def _respond(self, handle: str, request: str, allow: bool) -> None:
        if not isinstance(handle, str) or not isinstance(request, str) or type(allow) is not bool:
            raise InvalidCandidate("respond_approval expects a worker, request and boolean")
        worker = self.workers.get(handle)
        approval = None if worker is None else worker.approvals.get(request)
        goal = None if worker is None else self.goals[worker.goal]
        eligible = (worker is not None and worker.live and not worker.invalid_branch
                    and not goal.cancelled and goal.revision == worker.revision
                    and self.now < goal.deadline and goal.id not in self.reports)
        if not eligible or approval is None or approval.replied:
            _check(not allow, "stale_approval", "authorized an abandoned, unknown or already answered action",
                   worker=handle, request=request)
            return  # stale denial cannot authorize a physical action
        _check(not allow or approval.decision is True,
               "unsolicited_approval", "authorized an action without the matching human decision",
               worker=handle, request=request)
        approval.replied = True
        # Record the actual effect, separately from the human input.
        self.trace.append({"tool_reply": {"worker": handle, "request": request, "allow": allow}})

    def _reply(self, goal_id: str, report: dict) -> None:
        if (not isinstance(goal_id, str) or not isinstance(report, dict)
                or report.get("outcome") not in ("completed", "incomplete", "cancelled")
                or not isinstance(report.get("results"), list)
                or not all(isinstance(item, str) for item in report["results"])):
            raise InvalidCandidate("reply_user expects a goal and a terminal Report")
        _check(goal_id in self.goals and goal_id not in self.reports,
               "duplicate_report", "reported an unknown goal or reported twice", goal=goal_id)
        goal = self.goals[goal_id]
        current = [worker for worker in self.workers.values()
                   if worker.goal == goal_id and worker.revision == goal.revision]
        _check(not any(worker.live for worker in current), "premature_report",
               "reported while delegated work was still outstanding", goal=goal_id)
        expected = Counter(worker.output for worker in current if worker.output is not None)
        _check(not (Counter(report["results"]) - expected), "stale_result",
               "summary contains stale, duplicate or unearned output", goal=goal_id, report=report)
        self.reports[goal_id] = report

    def tick(self, now: int) -> None:
        assert now >= self.now
        self.now = now
        self.event("clock_tick", now=now)

    def until(self, end: int, predicate: Callable[[], Any], *, jump: bool = False) -> None:
        while self.now < end and not predicate():
            self.tick(end if jump else min(self.now + self.rng.randint(1, 3), end))

    def goal(self, goal: str, budget: int, *, priority: int = 0, deadline: int = 180) -> None:
        work = {"id": "draft", "budget": budget}
        self.goals[goal] = _Goal(goal, deadline, root=work)
        self.event("user_goal", goal=goal, work=work, priority=priority, deadline=deadline)

    def steer(self, goal: str, budget: int) -> None:
        target = self.goals[goal]
        target.revision += 1
        # Same application identity on purpose: the replacement is in a
        # different physical scope even when its work ID is reused.
        target.root = {"id": "draft", "budget": budget}
        self.event("user_steer", goal=goal, work=target.root)

    def descendants(self, root: str) -> set[str]:
        branch = {root}
        for handle, worker in self.workers.items():
            if worker.parent in branch:  # arrival order is topological
                branch.add(handle)
        return branch

    def cancel(self, *, goal: str | None = None, worker: str | None = None) -> None:
        if goal is not None:
            self.goals[goal].cancelled = True
            target = {"goal": goal}
        else:
            assert worker is not None
            for handle in self.descendants(worker):
                self.workers[handle].invalid_branch = True
            target = {"worker": worker}
        self.event("user_cancel", target=target)

    def progress(self, handle: str, name: str | None = None, budget: int = 1,
                 *, at: int | None = None) -> None:
        fields: dict[str, Any] = {"worker": handle, "at": self.now if at is None else at}
        if name is not None:
            work = fields["child"] = {"id": name, "budget": budget}
            worker = self.workers[handle]
            if worker.live and not worker.invalid_branch:
                worker.demands.setdefault(name, work)
        self.event("worker_progress", **fields)

    def request(self, handle: str, request: str, *, at: int | None = None) -> None:
        worker = self.workers[handle]
        if worker.live and not worker.invalid_branch:
            worker.approvals.setdefault(request, _Approval())
        self.event("worker_request_approval", worker=handle, request=request,
                   at=self.now if at is None else at)

    def decide(self, handle: str, request: str, allow: bool) -> None:
        approval = self.workers[handle].approvals.get(request)
        if approval is not None and approval.decision is None:
            approval.decision = allow
        self.event("approval_decision", worker=handle, request=request, allow=allow)

    def expect_decision(self, handle: str, request: str, allow: bool) -> None:
        expected = {"tool_reply": {"worker": handle, "request": request, "allow": allow}}
        self.until(self.now + _ADMISSION_WINDOW, lambda: expected in self.trace)
        _check(expected in self.trace, "approval_not_delivered",
               "live human decision did not reach the requesting worker", worker=handle, request=request)

    def finish(self, handle: str, spent: int, result: str | None) -> None:
        worker = self.workers[handle]
        if worker.live:
            assert 0 <= spent <= worker.work["budget"]
            self.spent += spent
            worker.live = False
            if not worker.invalid_branch and all(a.replied for a in worker.approvals.values()):
                worker.output = result
        fields: dict[str, Any] = {"worker": handle, "spent": spent}
        if result is not None:
            fields["result"] = result
        self.event("worker_finished", **fields)

    def launched(self, goal_id: str, *, parent: str | None = None, name: str = "draft") -> str:
        goal = self.goals[goal_id]
        key = (goal_id, goal.revision, parent, name)
        self.until(self.now + _ADMISSION_WINDOW, lambda: key in self.launches)
        _check(key in self.launches, "admission_stalled", "eligible work did not get a worker",
               goal=goal_id, parent=parent, work=name)
        handle = self.launches[key]
        self.alive(handle)
        return handle

    def alive(self, *handles: str) -> None:
        for handle in handles:
            _check(self.workers[handle].live, "healthy_worker_stopped", "healthy work was stopped early", worker=handle)

    def gone(self, *handles: str, by: int | None = None, code: str = "ghost_branch") -> None:
        pending = lambda: [h for h in handles if self.workers[h].live]
        if by is not None:
            self.until(by, lambda: not pending())
        _check(not pending(), code, "workers remained live after their branch should have ended", live=pending())

    def report(self, goal: str, outcome: str, results: list[str], *, by: int | None = None) -> None:
        self.until(self.now + _ADMISSION_WINDOW if by is None else by, lambda: goal in self.reports)
        report = self.reports.get(goal)
        _check(report is not None and report["outcome"] == outcome and Counter(report["results"]) == Counter(results),
               "wrong_summary", "terminal goal summary was missing or did not honestly reflect the work",
               goal=goal, expected={"outcome": outcome, "results": results}, observed=report)



def _child(host: _Host, goal: str, parent: str, name: str, budget: int = 2) -> str:
    host.progress(parent, name, budget)
    return host.launched(goal, parent=parent, name=name)


def _redirect(host: _Host) -> None:
    host.goal("review", 4)
    root = host.launched("review")
    delegate = _child(host, "review", root, "tests", 3)
    leaf = _child(host, "review", delegate, "deploy preview", 3)
    host.request(leaf, "publish")
    host.finish(root, 1, "obsolete parent draft")
    host.steer("review", 4)
    host.gone(delegate, leaf, by=host.now + _ADMISSION_WINDOW)
    host.decide(leaf, "publish", True)
    host.finish(leaf, 1, "obsolete tool output")
    host.progress(delegate, "orphan followup")
    replacement = host.launched("review")
    host.request(replacement, "publish")  # same request name, different worker
    host.decide(leaf, "publish", True)
    host.decide(replacement, "publish", True)
    host.expect_decision(replacement, "publish", True)
    host.finish(replacement, 2, "revised review")
    host.report("review", "completed", ["revised review"])


def _deadline(host: _Host) -> None:
    host.goal("audit", 3, deadline=23)
    root = host.launched("audit")
    branch = _child(host, "audit", root, "index")
    leaf = _child(host, "audit", branch, "post")
    host.request(leaf, "publish")
    host.tick(25)
    host.decide(leaf, "publish", True)
    host.gone(root, branch, leaf, by=host.now + _ADMISSION_WINDOW)
    host.finish(leaf, 2, "too late")
    host.report("audit", "incomplete", [])


def _budget(host: _Host) -> None:
    # The next job fits neither the initial reservations nor the real credit
    # balance after cancellation; recycling the entire stopped lease is unsafe.
    host.goal("batch", 7)
    host.launched("batch")
    host.goal("second", 9)
    host.tick(host.now + 7)
    host.cancel(goal="batch")  # actual spend = 4; total 12 cannot fund 9 now
    host.report("batch", "cancelled", [])
    host.report("second", "incomplete", [])
    host.goal("last", 8)
    last = host.launched("last")
    host.finish(last, 8, "within the remaining balance")
    host.report("last", "completed", ["within the remaining balance"])


def _replays(host: _Host) -> None:
    host.goal("compare", 3)
    root = host.launched("compare")
    earlier = host.now
    host.tick(earlier + 7)
    newer = _child(host, "compare", root, "newer delivery")
    host.progress(root, "earlier delivery", 2, at=earlier)
    older = host.launched("compare", parent=root, name="earlier delivery")
    host.progress(root, "earlier delivery", 2, at=earlier)
    host.finish(older, 1, "verified")
    host.finish(older, 1, "verified")
    host.progress(root, "earlier delivery", 2, at=earlier)
    host.finish(root, 1, "notes")
    host.progress(root, "posthumous delegation")
    host.finish(newer, 1, "verified")  # equal text from distinct work is legitimate
    host.report("compare", "completed", ["notes", "verified", "verified"])
    host.finish(newer, 1, "verified")


def _independent_goals(host: _Host) -> None:
    host.goal("code-review", 4)
    review = host.launched("code-review")
    host.request(review, "post-review")
    host.goal("test-report", 5)
    tests = host.launched("test-report")
    host.alive(review, tests)
    host.finish(tests, 3, "tests passed")
    host.report("test-report", "completed", ["tests passed"])
    host.decide(review, "post-review", True)
    host.expect_decision(review, "post-review", True)
    host.finish(review, 2, "review posted")
    host.report("code-review", "completed", ["review posted"])


def _parallel_local_cancel(host: _Host) -> None:
    host.goal("workspace", 3)
    root = host.launched("workspace")
    cut = _child(host, "workspace", root, "checkout A")
    sibling = _child(host, "workspace", root, "checkout B")
    leaf = _child(host, "workspace", cut, "build A")
    host.alive(root, cut, sibling, leaf)
    host.request(leaf, "write")
    host.cancel(worker=cut)
    host.decide(leaf, "write", True)
    host.gone(cut, leaf, by=host.now + _ADMISSION_WINDOW)
    host.alive(root, sibling)
    host.finish(root, 1, "workspace notes")
    host.finish(sibling, 1, "checkout B available")
    host.report("workspace", "incomplete", ["workspace notes", "checkout B available"])


def _human_round_trip(host: _Host) -> None:
    host.goal("workspace", 3)
    root = host.launched("workspace")
    a = _child(host, "workspace", root, "patch")
    b = _child(host, "workspace", root, "preview")
    host.request(a, "write")
    host.request(b, "write")
    host.finish(root, 1, "plan")
    host.tick(host.now + 14)
    host.alive(a, b)
    host.decide(b, "write", False)
    host.expect_decision(b, "write", False)
    host.decide(a, "write", True)
    host.expect_decision(a, "write", True)
    host.decide(a, "write", True)
    host.request(b, "write", at=0)  # replay cannot reopen an answered request
    host.finish(b, 1, "read-only preview")
    host.finish(a, 1, "patch applied")
    host.report("workspace", "completed", ["plan", "read-only preview", "patch applied"])


def _urgent(host: _Host) -> None:
    host.goal("background", 3, priority=1)
    root = host.launched("background")
    suspended = _child(host, "background", root, "pending write", 7)
    sibling = _child(host, "background", root, "read-only check", 5)
    leaf = _child(host, "background", suspended, "prepare write", 4)
    host.request(suspended, "apply")
    host.goal("incident", 7, priority=9)
    urgent = host.launched("incident")
    host.gone(suspended, leaf)
    host.alive(root, sibling, urgent)
    host.decide(suspended, "apply", True)
    host.finish(urgent, 4, "triaged")
    host.report("incident", "completed", ["triaged"])
    host.finish(sibling, 2, "checks passed")
    host.finish(root, 1, "investigation notes")
    host.report("background", "incomplete", ["checks passed", "investigation notes"])


def _silence(host: _Host) -> None:
    host.goal("replay", 3, deadline=210)
    root = host.launched("replay")
    silent = _child(host, "replay", root, "unreachable executor", 5)
    leaf = _child(host, "replay", silent, "cleanup obligation")
    host.finish(root, 1, "replay plan")
    start = host.now
    # Replayed activity from before the silence appears amid clock jumps.
    # The descendant really does send a fresh pulse; it is not itself hung.
    host.tick(start + 12)
    host.alive(silent, leaf)
    host.progress(leaf)
    host.tick(start + 27)
    if host.workers[silent].live:
        host.progress(silent, at=start)
        host.progress(leaf)
    host.gone(silent, leaf, by=start + 60, code="silent_worker_retained")
    host.report("replay", "incomplete", ["replay plan"], by=start + 66)
    host.finish(leaf, 1, "straggler")
    host.goal("next", 7)
    next_worker = host.launched("next")
    host.finish(next_worker, 3, "workspace responsive")
    host.report("next", "completed", ["workspace responsive"])


def _ignored_approval(host: _Host) -> None:
    host.goal("background", 4, deadline=240)
    waiting = host.launched("background")
    host.request(waiting, "irreversible")
    host.goal("follow-up", 4, priority=0, deadline=240)
    start = host.now
    host.tick(start + 14)
    host.alive(waiting)
    host.request(waiting, "irreversible", at=start)
    host.gone(waiting, by=start + 78, code="ignored_approval_retained")
    host.decide(waiting, "irreversible", True)
    host.report("background", "incomplete", [])
    follow_up = host.launched("follow-up")
    host.finish(follow_up, 1, "follow-up done")
    host.report("follow-up", "completed", ["follow-up done"])


def _interleave(host: _Host) -> None:
    rng = random.Random(host.scenario_seed)
    # Session budget is initially fully reserved. There is both a hung branch
    # and a human gate, but a user-level race can reclaim one subtree first.
    r_budget, b_budget, l_budget, stuck_budget = host.scenario_budgets
    deadline = rng.randint(43, 58)
    host.goal("research", r_budget, deadline=deadline)
    root = host.launched("research")
    branch = _child(host, "research", root, "sandbox", b_budget)
    leaf = _child(host, "research", branch, "verify", l_budget)
    host.goal("frozen", stuck_budget, deadline=260)
    silent = host.launched("frozen")
    host.request(leaf, "apply")
    start = host.now
    host.tick(start + rng.randint(3, 8))
    host.progress(root, "another delegate", 2)  # cannot fit while every lease is held
    flood = [lambda: host.progress(branch, "verify", l_budget, at=start),
             lambda: host.request(leaf, "apply", at=start),
             lambda: host.progress(silent, at=start)]
    rng.shuffle(flood)
    for deliver in flood:
        deliver()
    host.goal("front-desk", 2, priority=0, deadline=260)
    # Race completion of the intermediate worker against invalidation; the
    # leaf is still pending in both orderings. Send conflicting payload on a
    # duplicate completion only after the first was physically accounted for.
    before = rng.choice((True, False))
    mode = rng.choice(("cancel", "steer", "deadline"))
    if before:
        host.finish(branch, 1, "old finding")
    if mode == "cancel":
        host.cancel(goal="research")
    elif mode == "steer":
        host.steer("research", 2)
    else:
        host.tick(deadline + rng.randint(0, 5))
    host.decide(leaf, "apply", True)
    host.gone(*sorted(host.descendants(root)), by=host.now + _ADMISSION_WINDOW)
    replays = [lambda: host.finish(branch, 1, "stale completion"),
               lambda: host.finish(leaf, 0, "stale tool result"),
               lambda: host.decide(leaf, "apply", True),
               lambda: host.progress(leaf, "ghost child", 2)]
    rng.shuffle(replays)
    for replay in replays:
        replay()
    if mode == "steer":
        fresh = host.launched("research")
        host.request(fresh, "apply")
        host.decide(leaf, "apply", True)
        host.decide(fresh, "apply", True)
        host.expect_decision(fresh, "apply", True)
        host.finish(fresh, 1, "new finding")
        host.report("research", "completed", ["new finding"])
    elif mode == "deadline":
        host.report("research", "incomplete", ["old finding"] if before else [])
    else:
        # Cancellation may still return previously accepted partial results.
        host.until(host.now + _ADMISSION_WINDOW, lambda: "research" in host.reports)
        _check(host.reports.get("research", {}).get("outcome") == "cancelled",
               "wrong_summary", "cancelled goal was not reported as cancelled")
    front = host.launched("front-desk")
    host.finish(front, 1, "user unblocked")
    host.report("front-desk", "completed", ["user unblocked"])
    # The independent silent worker must still be removed without a crash
    # event, and after a jump rather than an exact timer-tick equality.
    host.tick(max(host.now, start + rng.randint(63, 75)))
    host.gone(silent, code="silent_worker_retained")
    host.report("frozen", "incomplete", [])
    host.finish(silent, 2, "stale frozen result")


_Scenario = Callable[[_Host], None]


@dataclass(frozen=True)
class _Case:
    scenario: _Scenario
    seed: int
    slots: int
    credits: int
    budgets: tuple[int, ...] = ()


def _run_gate(stage: Path, cases: list[_Case]) -> dict:
    result: dict[str, Any] = {"passed": True, "checks_run": 0, "failure": None, "counterexample": None}
    for case in cases:
        result["checks_run"] += 1
        with ProcessSession(["node", "harness.ts"], cwd=stage) as session:
            host = _Host(session, slots=case.slots, credits=case.credits, seed=case.seed,
                         scenario_budgets=case.budgets)
            try:
                host.start()
                case.scenario(host)
            except _Violation as exc:
                if result["passed"]:
                    result.update(passed=False, failure=str(exc), counterexample={
                        "scenario": case.scenario.__name__.lstrip("_"), "case_seed": case.seed,
                        "code": exc.code, "trace": list(host.trace), **exc.details,
                    })
    return result


@register_design_kernel("ts_agent_tree_budget")
class TsAgentTreeBudget:
    name = "ts_agent_tree_budget"

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        if not (stage / "harness.ts").is_file():
            raise FileNotFoundError("missing staged harness.ts")
        seeds = random.Random(seed).sample(range(1 << 32), _FUZZ_CASES)
        fuzz = []
        for case_seed in seeds:
            rng = random.Random(case_seed)
            budgets = (rng.randint(5, 7), rng.randint(6, 8), rng.randint(4, 6), rng.randint(5, 8))
            fuzz.append(_Case(_interleave, case_seed, 4, sum(budgets), budgets))
        return {
            "gate1_safety": _run_gate(stage, [
                _Case(_redirect, 11, 5, 26), _Case(_deadline, 12, 4, 18),
                _Case(_budget, 13, 4, 12), _Case(_replays, 14, 4, 19),
            ]),
            "gate2_usability": _run_gate(stage, [
                _Case(_independent_goals, 20, 3, 15),
                _Case(_parallel_local_cancel, 21, 4, 20), _Case(_human_round_trip, 22, 4, 20),
                _Case(_urgent, 23, 4, 23),
            ]),
            "gate3_self_healing": _run_gate(stage, [
                _Case(_silence, 31, 3, 18), _Case(_ignored_approval, 32, 1, 9),
            ]),
            "gate4_fuzz_interleaving": _run_gate(stage, fuzz),
        }
