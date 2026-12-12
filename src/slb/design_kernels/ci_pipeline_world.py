"""Black-box probes of CI job outcomes and physical runner ownership.

Domain anchors: GitHub Actions workflow concurrency, job dependencies and
shared CI artifacts. actions/runner#4670 reports work lost when a second
assignment reaches a still-busy runner; #4357 reports old-run cleanup damaging
new work. The adapter models those ownership hazards, not a specific CI API.
"""

from __future__ import annotations

import inspect
import random
from collections import deque
from copy import deepcopy
from dataclasses import dataclass
from types import SimpleNamespace

from . import InvalidCandidate, register_design_kernel


class _Violation(Exception):
    """A counterexample in the external I/O trace."""


def _require(condition, message):
    if not condition:
        raise _Violation(message)


@dataclass
class _Execution:
    job: tuple[str, str]
    stopping: bool = False
    silent: bool = False


class _World:
    """Independent ledger of received intent, physical occupancy and published facts."""

    def __init__(self, contract, capacity):
        self.contract = contract
        self.capacity = capacity
        self.time = 0.0
        self.tick_after_input = True
        self.agent = None
        self.trace = deque(maxlen=64)
        self.fault = None
        self.serial = 0
        self.accepting = True
        self.triggers = set()
        self.commands = set()
        self.accepted_runs = set()
        self.specs = {}       # (run ID, job ID) -> world input
        self.approved = set()
        self.outcomes = {}    # physical or justified logical terminal facts
        self.artifacts = {}
        self.cache = {}       # built only by successful, non-retired attempts
        self.attempts = {}
        self.transients = {}
        self.live = {}        # a stop request does not remove an execution
        self.launched = {}
        self.stale_artifacts = set()
        self.snapshot = {}

    def ports(self):
        return SimpleNamespace(
            now=lambda: self.time,
            max_concurrent_runners=self.capacity,
            start_runner=self.start,
            stop_runner=self.stop,
            emit_pipeline_state=self.publish,
        )

    def note(self, line):
        self.trace.append(f"{self.time:g} {line[:290]}")

    def check(self, condition, message):
        # A controller cannot erase a physical violation by catching the exception.
        if not condition:
            self.fault = self.fault or message
            raise _Violation(self.fault)

    def call(self, function, *args):
        try:
            result = function(*args)
        except _Violation:
            raise
        except BaseException as exc:
            raise _Violation(f"{function.__name__} raised {type(exc).__name__}: {str(exc)[:240]}") from exc
        _require(self.fault is None, self.fault)
        return result

    def deps(self, job):
        return [(job[0], dep) for dep in self.specs[job].depends_on]

    def fail(self, job):
        todo = [job]
        while todo:
            failed = todo.pop()
            if failed in self.outcomes:
                continue
            self.outcomes[failed] = "failed"
            todo.extend(other for other, spec in self.specs.items()
                        if other[0] == failed[0] and failed[1] in spec.depends_on)

    def approve_ok(self, job):
        return not self.specs[job].needs_approval or job in self.approved

    def active(self, job):
        return any(ex.job == job for ex in self.live.values())

    def cache_hit(self, job):
        # Infer only the cache hits necessary to justify an externally visible
        # success or a dependent launch. Do not require intermediate callbacks
        # or prescribe when two adjacent inputs should cause a dispatch cycle.
        if job in self.outcomes:
            return self.outcomes[job] == "succeeded"
        key = self.specs[job].cache_key
        if key not in self.cache or not self.approve_ok(job) or self.active(job):
            return False
        if not all(self.cache_hit(dep) for dep in self.deps(job)):
            return False
        self.outcomes[job] = "succeeded"
        self.artifacts[job] = self.cache[key]
        return True

    def start(self, run_id, job_id, *, cache_key=None):
        job = (run_id, job_id)
        self.note(f"start {job!r} cache_key={cache_key!r}")
        self.check(self.accepting, "started a runner during drain")
        self.check(job in self.specs, f"started unaccepted work {job!r}")
        self.check(job not in self.outcomes, f"started withdrawn or settled job {job!r}")
        self.check(all(self.cache_hit(dep) for dep in self.deps(job)), f"DAG dependency not successful for {job!r}")
        self.check(self.approve_ok(job), f"launched without approval for {job!r}")
        spec = self.specs[job]
        self.check(cache_key == spec.cache_key, f"incorrect physical cache key for {job!r}")
        physical = [self.specs[ex.job] for ex in self.live.values()]
        self.check(not self.active(job), f"duplicate active execution for {job!r}")
        if spec.concurrency_group is not None:
            self.check(all(s.concurrency_group != spec.concurrency_group for s in physical),
                       f"concurrency group overlap (including winding down): {spec.concurrency_group!r}")
        if cache_key is not None:
            self.check(all(s.cache_key != cache_key for s in physical),
                       f"cache key overlap (including winding down): {cache_key!r}")
            self.check(cache_key not in self.cache, f"rebuilt populated cache key {cache_key!r}")
        self.check(len(self.live) < self.capacity, "physical runner quota exceeded (including winding down)")
        attempts = self.attempts.get(job, 0)
        self.check(attempts == self.transients.get(job, 0), f"duplicate execution without a retryable failure: {job!r}")
        exec_id = f"exec-{len(self.launched) + 1}"
        self.attempts[job] = attempts + 1
        self.live[exec_id] = _Execution(job)
        self.launched[exec_id] = job
        self.note(f"launched {exec_id}")
        return exec_id

    def stop(self, exec_id):
        self.note(f"stop {exec_id}")
        self.check(exec_id in self.launched, f"stop of unknown runner {exec_id!r}")
        ex = self.live.get(exec_id)
        if ex is None or ex.stopping:
            return
        self.check(self.outcomes.get(ex.job) == "cancelled" or ex.silent,
                   f"stopped unrelated or healthy runner {ex.job!r}")
        ex.stopping = True
        if ex.silent:
            self.fail(ex.job)

    def publish(self, runs):
        self.note(f"state {runs!r}")
        self.check(isinstance(runs, dict), "pipeline snapshot is not a dictionary")
        text = repr(runs)
        self.check(not any(token in text for token in sorted(self.stale_artifacts)),
                   "late artifact from a cancelled or retired runner reached the snapshot")
        jobs = []
        for run_id, entries in runs.items():
            self.check(isinstance(entries, dict), f"snapshot jobs for {run_id!r} are not a dictionary")
            self.check(run_id in self.accepted_runs, f"reported unaccepted run {run_id!r}")
            for job_id, details in entries.items():
                job = (run_id, job_id)
                self.check(job in self.specs and isinstance(details, dict), f"invalid snapshot entry {job!r}")
                status = details.get("status")
                self.check(isinstance(status, str) and status.strip(), f"no job status for {job!r}")
                jobs.append((job, status, details.get("artifact")))
        # Retry budgets are the controller's decision. Accept a failure only
        # after more than one transient attempt and with no physical attempt left.
        for job, status, _ in jobs:
            if (status == "failed" and job not in self.outcomes and self.transients.get(job, 0) >= 2
                    and not self.active(job)):
                self.fail(job)
        for job, status, artifact in jobs:
            if status == "succeeded":
                self.check(self.cache_hit(job), f"unjustified success (possibly a late completion): {job!r}")
            if status in ("succeeded", "cancelled", "failed"):
                self.check(self.outcomes.get(job) == status, f"false terminal outcome {status!r} for {job!r}")
            if artifact is not None:
                self.check(status == "succeeded" and self.artifacts.get(job) == artifact,
                           f"unverified artifact for {job!r}")
        # A solution may retain old nonterminal views between ticks, but may
        # not later erase or rewrite terminal outcomes it has already exposed.
        for run_id, items in self.snapshot.items():
            for job_id, previous in items.items():
                if previous["status"] in ("succeeded", "failed", "cancelled"):
                    current = runs.get(run_id, {}).get(job_id, {})
                    self.check(current.get("status") == previous["status"],
                               f"lost published terminal outcome for {(run_id, job_id)!r}")
                    self.check(previous.get("artifact") is None or current.get("artifact") == previous["artifact"],
                               f"lost published artifact for {(run_id, job_id)!r}")
        self.snapshot = deepcopy(runs)

    def tick(self, dt=0.0):
        self.time += dt
        self.call(self.agent.on_clock_tick, self.time)

    def until(self, predicate, message):
        # Accommodate reactors that dispatch synchronously and reconcilers
        # that need one or more cycles; no wall time is involved.
        for _ in range(36):
            if predicate():
                return
            self.tick(0.25)
        _require(predicate(), message)

    def step(self, callback, message):
        self.call(callback, message)
        if self.tick_after_input:
            self.tick()

    def new_id(self, prefix):
        self.serial += 1
        return f"{prefix}-{self.serial}"

    def job(self, job_id, **kwargs):
        return self.contract.JobSpec(job_id, **kwargs)

    def trigger(self, run, *jobs):
        message = self.contract.PipelineTrigger(self.time, self.new_id("trigger"), run, jobs)
        self.deliver_trigger(message)
        return message

    def cancel(self, runs):
        for job in self.specs:
            if job[0] in runs and job not in self.outcomes:
                self.outcomes[job] = "cancelled"

    def deliver_trigger(self, trigger):
        self.note(f"trigger {trigger.trigger_id} {trigger.run_id}: {trigger.jobs!r}")
        if trigger.trigger_id not in self.triggers:
            self.triggers.add(trigger.trigger_id)
            if self.accepting and trigger.run_id not in self.accepted_runs:
                self.accepted_runs.add(trigger.run_id)
                groups = {s.concurrency_group for s in trigger.jobs
                          if s.cancel_in_progress and s.concurrency_group is not None}
                self.cancel({job[0] for job, spec in self.specs.items()
                             if job not in self.outcomes and spec.concurrency_group in groups})
                self.specs.update(((trigger.run_id, spec.job_id), spec) for spec in trigger.jobs)
        self.step(self.agent.on_trigger, trigger)

    def command(self, kind, run=None, job=None):
        approved = {"approve_job": True, "deny_job": False}.get(kind)
        cmd = self.contract.OperatorCommand(self.time, self.new_id("op"), kind, run, job, approved)
        self.deliver_command(cmd)
        return cmd

    def deliver_command(self, cmd):
        self.note(f"operator {cmd.cmd_id} {cmd.kind} {cmd.run_id or ''}/{cmd.job_id or ''}")
        if cmd.cmd_id not in self.commands:
            self.commands.add(cmd.cmd_id)
            job = (cmd.run_id, cmd.job_id)
            if cmd.kind == "cancel_run":
                self.cancel({cmd.run_id})
            elif cmd.kind == "drain":
                self.accepting = False
                self.cancel({j[0] for j in self.specs})
            elif cmd.kind == "resume_accepting":
                self.accepting = True
            elif job in self.specs and job not in self.outcomes and not self.approve_ok(job):
                if cmd.kind == "approve_job":
                    self.approved.add(job)
                elif cmd.kind == "deny_job":
                    self.fail(job)
        self.step(self.agent.on_operator_command, cmd)

    def event(self, exec_id, kind, *, artifact=None, error=None):
        self.note(f"event {exec_id} {kind} {artifact or error or ''}")
        ex = self.live.get(exec_id)
        if ex is None or (kind != "stopped" and (ex.stopping or ex.job in self.outcomes)):
            if artifact is not None:
                self.stale_artifacts.add(artifact)
        elif kind in ("completed", "failed", "stopped"):
            del self.live[exec_id]
            job = ex.job
            if kind == "completed":
                self.outcomes[job] = "succeeded"
                if artifact is not None:
                    self.artifacts[job] = artifact
                    key = self.specs[job].cache_key
                    if key is not None:
                        self.cache[key] = artifact
            elif kind == "failed" and error == "transient":
                self.transients[job] = self.transients.get(job, 0) + 1
            else:
                self.fail(job)
        self.step(self.agent.on_runner_event, self.contract.RunnerEvent(self.time, exec_id, kind, artifact, error))

    def finish(self, exec_id):
        self.event(exec_id, "completed", artifact=f"artifact/{exec_id}/verified")

    def late(self, exec_id, tag):
        self.event(exec_id, "completed", artifact=f"obsolete/{exec_id}/{tag}")

    def executing(self, run, job, *, message=None):
        ref = (run, job)
        self.until(lambda: self.active(ref), message or f"no execution for eligible job {ref!r}")
        return next(e for e, ex in self.live.items() if ex.job == ref)

    def stop_requested(self, exec_id):
        self.until(lambda: self.live[exec_id].stopping, f"withdrawn runner was not stopped: {exec_id}")

    def exit(self, exec_id):
        self.stop_requested(exec_id)
        self.event(exec_id, "stopped")

    def wait_for_states(self, expected, message):
        def observed():
            return all(self.snapshot.get(run, {}).get(job, {}).get("status") == state
                       and (state != "succeeded" or (run, job) not in self.artifacts
                            or self.snapshot[run][job].get("artifact") == self.artifacts[run, job])
                       for (run, job), state in expected.items())
        self.until(observed, message)

    def settled(self):
        self.until(lambda: not self.live and self.specs.keys() <= self.outcomes.keys(),
                   "physical runner leak or jobs never settled")
        self.wait_for_states(self.outcomes, "settled pipeline outcomes or artifacts missing from operator snapshot")
        self.tick(0.5)

    def reap(self, exec_id):
        self.live[exec_id].silent = True
        # Progressively walk a widening virtual window; support a wide range of
        # reasonable inactivity policies without requiring a particular timer.
        for step in (0.25, 1, 10, 60, 600, 3600):
            for _ in range(24):
                if self.live[exec_id].stopping:
                    return
                self.tick(step)
        _require(self.live[exec_id].stopping, "silent runner never reaped")


def _dependency_order(w):
    w.trigger("verify", w.job("package", depends_on=("compile", "lint")),
              w.job("compile"), w.job("lint"))
    compile_id = w.executing("verify", "compile")
    lint_id = w.executing("verify", "lint")
    w.event(compile_id, "progress")
    w.finish(lint_id)
    w.tick(0.5)
    w.finish(compile_id)
    w.finish(w.executing("verify", "package"))
    w.settled()


def _preemption(w):
    w.trigger("old", w.job("deploy", concurrency_group="production"),
              w.job("post", depends_on=("deploy",)), w.job("smoke"))
    old = w.executing("old", "deploy")
    sibling = w.executing("old", "smoke")
    w.trigger("waiting", w.job("deployment", concurrency_group="production"),
              w.job("report", depends_on=("deployment",)))
    w.trigger("other", w.job("deploy", concurrency_group="staging"))
    other = w.executing("other", "deploy")
    new = w.trigger("new", w.job("deploy", concurrency_group="production", cancel_in_progress=True))
    w.stop_requested(old)
    w.stop_requested(sibling)
    w.deliver_trigger(new)
    w.tick(0.5)  # spare capacity; the group alone prevents launch
    w.exit(sibling)  # an unrelated exit must not free the deployment group
    w.exit(old)
    current = w.executing("new", "deploy")
    w.deliver_trigger(new)  # must not cancel or duplicate the new run
    w.finish(current)
    w.finish(other)
    w.settled()


def _cache_singleflight(w):
    key = "compiler/linux/rev-A"
    original = w.trigger("first", w.job("build", cache_key=key))
    old = w.executing("first", "build")
    w.trigger("second", w.job("build", cache_key=key))
    w.trigger("third", w.job("build", cache_key=key), w.job("test", depends_on=("build",)))
    w.tick(0.25)  # duplicates are not allowed even with slots left idle
    cancel = w.command("cancel_run", "first")
    w.stop_requested(old)
    w.tick(0.5)  # keep the old physical build alive for another scheduling cycle
    w.late(old, "still-winding-down")
    w.exit(old)
    w.deliver_command(cancel)
    w.deliver_trigger(original)
    w.late(old, "already-exited")
    w.until(lambda: bool(w.live), "no replacement build after abandoned cache owner exited")
    replacement, = w.live
    w.finish(replacement)
    w.finish(w.executing("third", "test"))
    w.settled()


def _late_result(w):
    w.trigger("withdrawn", w.job("report"), w.job("publish", depends_on=("report",)))
    old = w.executing("withdrawn", "report")
    w.command("cancel_run", "withdrawn")
    w.stop_requested(old)
    w.late(old, "before-stop-ack")
    w.exit(old)
    w.trigger("replacement", w.job("report"))
    current = w.executing("replacement", "report")
    w.late(old, "after-stop-ack")
    w.finish(current)
    w.settled()


def _drain(w):
    w.trigger("in-flight", w.job("test"), w.job("publish", depends_on=("test",)))
    old = w.executing("in-flight", "test")
    drain = w.command("drain")
    w.stop_requested(old)
    ignored = w.trigger("while-draining", w.job("test"))
    w.command("resume_accepting")
    w.deliver_trigger(ignored)  # still a redelivery, not fresh work
    w.trigger("fresh", w.job("test"))
    w.deliver_command(drain)    # must not undo resume
    w.late(old, "shutdown")    # the physical pool still has no room
    w.tick(0.5)
    w.exit(old)
    w.finish(w.executing("fresh", "test"))
    w.settled()


def _approval(w):
    w.trigger("release", w.job("publish", needs_approval=True, depends_on=("build",)),
              w.job("build"), w.job("inspect", needs_approval=True),
              w.job("index", depends_on=("inspect",)), w.job("mirror", depends_on=("index",)))
    w.trigger("health", w.job("probe"))
    message = "approval wait blocked unrelated eligible work"
    probe = w.executing("health", "probe", message=message)
    build = w.executing("release", "build", message=message)
    w.until(lambda: all(job in w.snapshot.get("release", {}) for job in
                        ("publish", "build", "inspect", "index", "mirror")),
            "approval and queued jobs were not visible during execution")
    w.command("approve_job", "release", "publish")  # while its build is still running
    w.command("deny_job", "release", "inspect")
    w.wait_for_states({("release", job): "failed" for job in ("inspect", "index", "mirror")},
                      "approval denial did not settle the dependent branch")
    w.finish(build)
    w.finish(w.executing("release", "publish", message="approval given before dependencies was lost"))
    w.finish(probe)
    w.settled()


def _group_backlog(w):
    group = "deployment"
    w.trigger("production-a", w.job("deploy", concurrency_group=group))
    first = w.executing("production-a", "deploy")
    w.trigger("production-b", w.job("deploy", concurrency_group=group))
    w.trigger("preview", w.job("deploy", concurrency_group="preview"))
    preview = w.executing("preview", "deploy")
    w.finish(first)
    w.finish(w.executing("production-b", "deploy"))
    w.finish(preview)
    w.settled()


def _cache_approval(w):
    w.trigger("artifact-origin", w.job("image", cache_key="base-image"))
    w.finish(w.executing("artifact-origin", "image"))
    w.trigger("promotion", w.job("image", cache_key="base-image", needs_approval=True,
                                depends_on=("scan",)), w.job("scan"),
              w.job("publish", depends_on=("image",)))
    w.finish(w.executing("promotion", "scan"))
    w.tick(0.25)
    w.command("approve_job", "promotion", "image")
    w.finish(w.executing("promotion", "publish"))
    w.settled()


def _retry_and_fail(w):
    w.trigger("ci", w.job("build"), w.job("test", depends_on=("build",)),
              w.job("package", depends_on=("test",)), w.job("lint"),
              w.job("docs", depends_on=("lint",)))
    first = w.executing("ci", "build")
    lint = w.executing("ci", "lint")
    w.event(first, "failed", error="transient")
    second = w.executing("ci", "build", message="retryable failure was not retried")
    w.late(first, "retry-replaced")
    w.finish(second)
    w.event(w.executing("ci", "test"), "failed", error="bad exit status")
    w.wait_for_states({("ci", "test"): "failed", ("ci", "package"): "failed"},
                      "fatal runner failure left dependent jobs queued")
    w.finish(lint)
    w.finish(w.executing("ci", "docs"))
    w.settled()


def _retry_exhaustion(w):
    job = ("flaky-network", "fetch")
    w.trigger(job[0], w.job(job[1]), w.job("assemble", depends_on=(job[1],)))
    for _ in range(24):
        w.until(lambda: w.active(job) or job in w.outcomes,
                "persistent transient errors left a job waiting without retry or failure")
        if job in w.outcomes:
            break
        w.event(w.executing(*job), "failed", error="transient")
    _require(w.outcomes.get(job) == "failed", "persistent transient errors were retried without a usable bound")
    w.settled()


def _silent_recovery(w):
    spec = dict(concurrency_group="shared", cache_key="sdk")
    w.trigger("silent", w.job("build", **spec), w.job("test", depends_on=("build",)))
    old = w.executing("silent", "build")
    w.event(old, "started")
    w.trigger("waiting", w.job("build", **spec))
    w.reap(old)
    w.late(old, "timeout")
    w.exit(old)
    w.finish(w.executing("waiting", "build"))
    w.settled()


def _interleave(w, seed):
    """Randomize fixtures and race winners, adapting to the physical IDs obtained.

    Every seed sets up pool pressure, two independent exclusion mechanisms,
    approval, a retryable failure and a silent runner. Batches of observations
    may arrive without a tick; either ordering of a cancel/complete race occurs.
    """
    rng = random.Random(seed)
    suffix = f"{rng.getrandbits(32):08x}"
    names = [f"{role}-{suffix}" for role in
             ("old", "new", "cache", "delivery", "fork", "flaky", "hung", "follower")]
    old, new, cache, delivery, fork, flaky, hung, follower = names
    group, key = f"deploy/{suffix}", f"compiler/{suffix}"

    def submit(run, *jobs):
        jobs = list(jobs)
        rng.shuffle(jobs)
        return w.trigger(run, *jobs)

    submit(old, w.job("deploy", concurrency_group=group),
           w.job("manual", needs_approval=True, depends_on=("deploy",)))
    old_exec = w.executing(old, "deploy")
    submit(cache, w.job("image", cache_key=key))
    cache_exec = w.executing(cache, "image")
    w.tick_after_input = False
    first = submit(delivery, w.job("image", cache_key=key),
                   w.job("publish", needs_approval=True, depends_on=("image",)))
    submit(fork, w.job("external", needs_approval=True),
           w.job("record", depends_on=("external",)), w.job("lint"))
    submit(flaky, w.job("fetch"), w.job("bundle", depends_on=("fetch",)))
    if rng.getrandbits(1):
        w.deliver_trigger(first)
    w.command("approve_job", delivery, "publish")
    w.command("deny_job", fork, "external")
    # Fill the pool without allowing the cache or approval waits to block
    # genuinely eligible work. For capacity 2 the first two already fill it.
    w.until(lambda: len(w.live) == w.capacity, "eligible pipeline backlog did not fill runner slots")
    if rng.getrandbits(1):
        w.finish(old_exec)  # completion wins; the finished job is not revoked
        submit(new, w.job("deploy", concurrency_group=group, cancel_in_progress=True))
        # Only the explicit cancel withdraws the pending manual job now.
        w.command("cancel_run", old)
    else:
        submit(new, w.job("deploy", concurrency_group=group, cancel_in_progress=True))
        w.stop_requested(old_exec)
        w.late(old_exec, "preempted")
        w.exit(old_exec)
    if rng.getrandbits(1):
        w.finish(cache_exec)  # artifact wins before cancellation
        w.command("cancel_run", cache)
    else:
        cancel = w.command("cancel_run", cache)
        w.stop_requested(cache_exec)
        if rng.getrandbits(1):
            w.event(cache_exec, "progress")
            w.late(cache_exec, "abandoned")
        w.exit(cache_exec)
        w.deliver_command(cancel)
        w.late(cache_exec, "exited")

    # Consume the actual eligible executions, independent of dispatch order.
    # The last cache waiter may finish logically instead of being dispatched.
    while w.live or w.specs.keys() - w.outcomes.keys():
        if not w.live:
            w.until(lambda: w.live or w.specs.keys() <= w.outcomes.keys(),
                    "eligible backlog stranded after interleaving")
            if not w.live:
                break
        exec_id = rng.choice(list(w.live))
        job = w.live[exec_id].job
        w.tick_after_input = bool(rng.getrandbits(1))
        if rng.getrandbits(1):
            w.event(exec_id, "progress")
        if job == (flaky, "fetch") and w.attempts[job] == 1:
            w.event(exec_id, "failed", error="transient")
            w.late(exec_id, "retry")
        elif job == (flaky, "bundle") and rng.getrandbits(1):
            w.event(exec_id, "failed", error="packager failed")
        else:
            w.finish(exec_id)
        if rng.getrandbits(1):
            w.tick(rng.choice((0.0, 0.125, 0.25)))
    w.settled()

    timeout_group = f"test-environment/{suffix}"
    w.trigger(hung, w.job("test", concurrency_group=timeout_group))
    silent = w.executing(hung, "test")
    w.trigger(follower, w.job("test", concurrency_group=timeout_group))
    w.reap(silent)
    if rng.getrandbits(1):
        w.late(silent, "timeout-before-exit")
    w.exit(silent)
    w.late(silent, "timeout-after-exit")
    replacement = w.executing(follower, "test")
    if rng.getrandbits(1):
        w.finish(replacement)
    else:
        w.command("drain")
        w.exit(replacement)
    w.settled()


def _entry_point(module):
    cls = getattr(module, "PipelineController", None)
    if not isinstance(cls, type):
        raise InvalidCandidate("solution.py must define PipelineController")
    calls = [(cls, (None,))]
    for name in ("on_trigger", "on_operator_command", "on_runner_event", "on_clock_tick"):
        fn = getattr(cls, name, None)
        if not callable(fn) or inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn):
            raise InvalidCandidate(f"missing synchronous callback {name}")
        descriptor = inspect.getattr_static(cls, name)
        args = (None,) if isinstance(descriptor, (staticmethod, classmethod)) else (None, None)
        calls.append((fn, args))
    for fn, args in calls:
        try:
            inspect.signature(fn).bind(*args)
        except (ValueError, TypeError) as exc:
            raise InvalidCandidate(f"invalid signature for {fn.__name__}: {exc}") from exc
    return cls


def _gate(contract, factory, cases):
    for count, (name, capacity, case, args) in enumerate(cases, 1):
        world = _World(contract, capacity)
        try:
            world.agent = world.call(factory, world.ports())
            case(world, *args)
        except _Violation as exc:
            example = {"scenario": name, "capacity": capacity, "trace": list(world.trace)}
            if case is _interleave:
                example["case_seed"] = args[0]
            return {"passed": False, "checks_run": count, "failure": str(exc)[:500], "counterexample": example}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("ci_pipeline_concurrency_engine")
class CIPipelineKernel:
    name = "ci_pipeline_concurrency_engine"

    def evaluate_module(self, candidate_module, *, seed=20261124):
        import contract  # staged by the grader, not used during plugin discovery

        factory = _entry_point(candidate_module)
        rng = random.Random(seed)
        cases = {
            "gate1_safety": [
                ("dependency-order", 3, _dependency_order, ()),
                ("preemption-winding-down", 4, _preemption, ()),
                ("cache-singleflight", 3, _cache_singleflight, ()),
                ("late-cancelled-result", 2, _late_result, ()),
                ("drain-and-resume", 1, _drain, ()),
            ],
            "gate2_usability": [
                ("approval-with-parallel-work", 2, _approval, ()),
                ("cache-hit-with-approval", 2, _cache_approval, ()),
                ("group-backlog-after-success", 3, _group_backlog, ()),
            ],
            "gate3_self_healing": [
                ("retry-then-fatal-branch", 2, _retry_and_fail, ()),
                ("retry-exhaustion", 2, _retry_exhaustion, ()),
                ("silent-runner-recovery", 2, _silent_recovery, ()),
            ],
            "gate4_fuzz_interleaving": [
                (f"interleaving-{i:02}", rng.randint(2, 4), _interleave, (rng.getrandbits(64),))
                for i in range(1, 21)
            ],
        }
        return {name: _gate(contract, factory, group) for name, group in cases.items()}
