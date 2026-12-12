"""Event-driven CI scheduler with separate job outcomes and runner leases.

DAG edges, open runs, and resource waiters are indexed. A logical job may
settle before its runner exits; only the execution route owns physical leases.
"""

from collections import OrderedDict
from dataclasses import dataclass, field
from heapq import heappop, heappush
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from contract import OperatorCommand, PipelineTrigger, RunnerEvent, WorldBackend


IDLE_TIMEOUT_S = 120.0
MAX_ATTEMPTS = 3
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
_Resource = tuple[str, str]


@dataclass(eq=False)
class _Job:
    run_id: str
    job_id: str
    group: str | None
    cache_key: str | None
    dependencies_left: int
    approval_pending: bool
    children: list["_Job"] = field(default_factory=list)
    status: str = ""
    blocker: _Resource | None = None
    exec_id: str | None = None
    attempts: int = 0

    def resources(self):
        if self.cache_key is not None:
            yield "cache", self.cache_key
        if self.group is not None:
            yield "group", self.group


@dataclass
class _Attempt:
    job: _Job
    last_activity: float
    stopping: bool = False


class PipelineController:
    def __init__(self, world: "WorldBackend") -> None:
        self._world = world
        self.runs = {}
        self._snapshot_dirty = False
        self._accepting = True
        self._seen_triggers = set()
        self._seen_commands = set()
        self._open_runs = {}          # run ID -> unfinished jobs by job ID
        self._group_runs = {}         # group -> unfinished job count per run
        self._artifact_cache = {}

        self._executions = {}         # execution ID -> physical lease, including stopping leases
        self._owners = {}             # (resource kind, name) -> execution ID
        self._blocked = {}            # currently held resource -> waiting jobs in arrival order
        self._cache_waiters = {}      # key -> eligible jobs, including those blocked elsewhere
        self._to_check = OrderedDict()
        self._launchable = OrderedDict()

        self._clock = world.now()
        self._deadlines = []

    def on_trigger(self, trigger: "PipelineTrigger") -> None:
        if trigger.trigger_id in self._seen_triggers:
            return
        self._seen_triggers.add(trigger.trigger_id)
        run_id = trigger.run_id
        if not self._accepting or run_id in self.runs:
            return

        # Select victims from the OLD logical work, not from physical owners.
        victims = {}
        for spec in trigger.jobs:
            if spec.cancel_in_progress and spec.concurrency_group is not None:
                victims.update(self._group_runs.get(spec.concurrency_group, {}))
        for victim in victims:
            self._cancel_run(victim)

        jobs = {
            spec.job_id: _Job(run_id, spec.job_id, spec.concurrency_group, spec.cache_key,
                              len(spec.depends_on), spec.needs_approval)
            for spec in trigger.jobs
        }
        self.runs[run_id] = {}
        self._snapshot_dirty = True
        if jobs:
            self._open_runs[run_id] = jobs
        for spec in trigger.jobs:
            job = jobs[spec.job_id]
            for dep in spec.depends_on:
                jobs[dep].children.append(job)
            if job.group is not None:
                counts = self._group_runs.setdefault(job.group, {})
                counts[run_id] = counts.get(run_id, 0) + 1
            self._activate_when_ready(job)
        self._dispatch()
        self._publish()

    def on_operator_command(self, cmd: "OperatorCommand") -> None:
        if cmd.cmd_id in self._seen_commands:
            return
        self._seen_commands.add(cmd.cmd_id)
        if cmd.kind == "cancel_run":
            self._cancel_run(cmd.run_id)
        elif cmd.kind == "drain":
            self._accepting = False
            for run_id in tuple(self._open_runs):
                self._cancel_run(run_id)
        elif cmd.kind == "resume_accepting":
            self._accepting = True
        elif cmd.kind in ("approve_job", "deny_job"):
            job = self._open_runs.get(cmd.run_id, {}).get(cmd.job_id)
            if job is not None and job.approval_pending:
                job.approval_pending = False
                if cmd.kind == "approve_job":
                    self._activate_when_ready(job)
                else:
                    self._fail_branch(job)
        self._dispatch()
        self._publish()

    def on_runner_event(self, event: "RunnerEvent") -> None:
        attempt = self._executions.get(event.exec_id)
        if attempt is None:
            return
        if attempt.stopping:
            if event.kind != "stopped":
                return
            self._release_execution(event.exec_id, attempt)
        elif event.kind in ("started", "progress"):
            attempt.last_activity = max(attempt.last_activity, event.time_s)
            return
        elif event.kind in ("completed", "failed", "stopped"):
            self._release_execution(event.exec_id, attempt)
            job = attempt.job
            if event.kind == "completed":
                if job.cache_key is not None and event.artifact is not None:
                    self._store_artifact(job.cache_key, event.artifact)
                self._succeed(job, event.artifact)
            elif (event.kind == "failed" and event.error == "transient"
                  and job.attempts < MAX_ATTEMPTS):
                self._activate_when_ready(job)
            else:
                self._fail_branch(job)
        else:
            return
        self._dispatch()
        self._publish()

    def on_clock_tick(self, now_s: float) -> None:
        self._clock = max(self._clock, now_s)
        while self._deadlines and self._deadlines[0][0] <= self._clock:
            _, exec_id = heappop(self._deadlines)
            attempt = self._executions.get(exec_id)
            if attempt is None or attempt.stopping:
                continue
            # Keep one alarm per attempt; activity renews it lazily.
            deadline = attempt.last_activity + IDLE_TIMEOUT_S
            if deadline > self._clock:
                heappush(self._deadlines, (deadline, exec_id))
            else:
                self._fail_branch(attempt.job)
                self._request_stop(attempt.job)
        self._dispatch()
        self._publish()

    def _set_status(self, job, status, artifact=None):
        job.status = status
        view = {"status": status}
        if artifact is not None:
            view["artifact"] = artifact
        self.runs[job.run_id][job.job_id] = view
        self._snapshot_dirty = True

    def _activate_when_ready(self, job):
        if job.approval_pending:
            self._set_status(job, "waiting_for_approval")
        elif job.dependencies_left:
            self._set_status(job, "waiting_for_dependencies")
        else:
            self._set_status(job, "queued")
            if job.cache_key is not None:
                self._cache_waiters.setdefault(job.cache_key, {})[job] = None
            self._to_check[job] = None

    def _dispatch(self):
        # Check new/unblocked jobs even with a full pool: a cache hit can
        # complete a DAG edge without owning a group, key, or runner slot.
        while self._accepting:
            if self._to_check:
                job, _ = self._to_check.popitem(last=False)
                if job.cache_key in self._artifact_cache:
                    self._succeed(job, self._artifact_cache[job.cache_key])
                elif not self._park_if_blocked(job):
                    self._launchable[job] = None
            elif self._launchable and len(self._executions) < self._world.max_concurrent_runners:
                job, _ = self._launchable.popitem(last=False)
                # A different job may have taken a resource since this job queued.
                if not self._park_if_blocked(job):
                    self._launch(job)
            else:
                break

    def _park_if_blocked(self, job):
        for resource in job.resources():
            if resource in self._owners:
                job.blocker = resource
                self._blocked.setdefault(resource, {})[job] = None
                return True
        return False

    def _remove_from_queues(self, job):
        self._to_check.pop(job, None)
        self._launchable.pop(job, None)
        if job.blocker is not None:
            waiting = self._blocked[job.blocker]
            del waiting[job]
            if not waiting:
                del self._blocked[job.blocker]
            job.blocker = None

    def _unsubscribe_cache(self, job):
        waiting = self._cache_waiters.get(job.cache_key)
        if waiting is not None:
            waiting.pop(job, None)
            if not waiting:
                del self._cache_waiters[job.cache_key]

    def _store_artifact(self, key, artifact):
        self._artifact_cache[key] = artifact
        for job in self._cache_waiters.get(key, ()):
            self._remove_from_queues(job)
            self._to_check[job] = None

    def _launch(self, job):
        self._unsubscribe_cache(job)
        exec_id = self._world.start_runner(job.run_id, job.job_id, cache_key=job.cache_key)
        job.exec_id = exec_id
        job.attempts += 1
        last_activity = max(self._clock, self._world.now())
        self._executions[exec_id] = _Attempt(job, last_activity)
        for resource in job.resources():
            self._owners[resource] = exec_id
        heappush(self._deadlines, (last_activity + IDLE_TIMEOUT_S, exec_id))
        self._set_status(job, "running")

    def _request_stop(self, job):
        if job.exec_id is not None:
            attempt = self._executions[job.exec_id]
            if not attempt.stopping:
                attempt.stopping = True
                self._world.stop_runner(job.exec_id)

    def _release_execution(self, exec_id, attempt):
        del self._executions[exec_id]
        attempt.job.exec_id = None
        for resource in attempt.job.resources():
            del self._owners[resource]
            for job in self._blocked.pop(resource, ()):
                job.blocker = None
                self._to_check[job] = None

    def _settle(self, job, outcome, artifact=None):
        self._remove_from_queues(job)
        self._unsubscribe_cache(job)
        self._set_status(job, outcome, artifact)
        unfinished = self._open_runs[job.run_id]
        del unfinished[job.job_id]
        if not unfinished:
            del self._open_runs[job.run_id]
        if job.group is not None:
            counts = self._group_runs[job.group]
            counts[job.run_id] -= 1
            if not counts[job.run_id]:
                del counts[job.run_id]
            if not counts:
                del self._group_runs[job.group]

    def _succeed(self, job, artifact):
        self._settle(job, "succeeded", artifact)
        for child in job.children:
            if child.status not in TERMINAL:
                child.dependencies_left -= 1
                if not child.dependencies_left and not child.approval_pending:
                    self._activate_when_ready(child)
        job.children.clear()

    def _fail_branch(self, root):
        todo = [root]
        while todo:
            job = todo.pop()
            if job.status not in TERMINAL:
                self._settle(job, "failed")
                todo.extend(job.children)
                job.children.clear()

    def _cancel_run(self, run_id):
        for job in tuple(self._open_runs.get(run_id, {}).values()):
            self._settle(job, "cancelled")
            job.children.clear()
            self._request_stop(job)

    def _publish(self):
        if self._snapshot_dirty:
            snapshot = {run: {job: view.copy() for job, view in jobs.items()}
                        for run, jobs in self.runs.items()}
            self._snapshot_dirty = False
            self._world.emit_pipeline_state(snapshot)
