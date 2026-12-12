"""Tick-driven reconciler with separate job outcomes and physical custody.

The input journal preserves delivery order between ticks. Folding it updates
facts but does not launch or stop anything. Only reconciliation changes the
physical world, and it derives resource occupancy from the execution ledger.
"""

from dataclasses import dataclass

from contract import JobSpec, OperatorCommand, PipelineTrigger, RunnerEvent, WorldBackend


_SILENCE_SECONDS = 60.0
_MAX_ATTEMPTS = 2


@dataclass
class _Job:
    spec: JobSpec
    approved: bool = False
    attempts: int = 0
    outcome: str | None = None
    artifact: str | None = None


@dataclass
class _Execution:
    run_id: str
    job: _Job
    heard_at: float
    stopping: bool = False


class PipelineController:
    def __init__(self, world: WorldBackend) -> None:
        self._world = world
        self._accepting = True
        self._seen_triggers: set[str] = set()
        self._seen_commands: set[str] = set()
        self._plans: dict[str, dict[str, _Job]] = {}
        self._executions: dict[str, _Execution] = {}
        self._cache: dict[str, str] = {}
        self._inbox: list[PipelineTrigger | OperatorCommand | RunnerEvent] = []
        self._now = float("-inf")

    def on_trigger(self, trigger: PipelineTrigger) -> None:
        self._inbox.append(trigger)

    def on_operator_command(self, cmd: OperatorCommand) -> None:
        self._inbox.append(cmd)

    def on_runner_event(self, event: RunnerEvent) -> None:
        self._inbox.append(event)

    def on_clock_tick(self, now_s: float) -> None:
        self._now = max(self._now, now_s)
        inbox, self._inbox = self._inbox, []
        for item in inbox:
            if isinstance(item, PipelineTrigger):
                self._accept(item)
            elif isinstance(item, OperatorCommand):
                self._record_intent(item)
            else:
                self._observe(item)

        self._reconcile_stops()
        self._reconcile_launches()
        self._world.emit_pipeline_state(self.runs)

    @staticmethod
    def _cancel(jobs: dict[str, _Job]) -> None:
        for job in jobs.values():
            if job.outcome is None:
                job.outcome = "cancelled"

    def _accept(self, trigger: PipelineTrigger) -> None:
        if trigger.trigger_id in self._seen_triggers:
            return
        # A delivery ignored during drain must stay ignored after resume.
        self._seen_triggers.add(trigger.trigger_id)
        if not self._accepting or trigger.run_id in self._plans:
            return

        superseding = {spec.concurrency_group for spec in trigger.jobs
                       if spec.cancel_in_progress and spec.concurrency_group is not None}
        if superseding:
            for jobs in self._plans.values():
                if any(job.outcome is None and job.spec.concurrency_group in superseding
                       for job in jobs.values()):
                    self._cancel(jobs)
        self._plans[trigger.run_id] = {spec.job_id: _Job(spec) for spec in trigger.jobs}

    def _record_intent(self, cmd: OperatorCommand) -> None:
        if cmd.cmd_id in self._seen_commands:
            return
        self._seen_commands.add(cmd.cmd_id)
        if cmd.kind == "drain":
            self._accepting = False
            for jobs in self._plans.values():
                self._cancel(jobs)
            return
        if cmd.kind == "resume_accepting":
            self._accepting = True
            return

        jobs = self._plans.get(cmd.run_id)
        if jobs is None:
            return
        if cmd.kind == "cancel_run":
            self._cancel(jobs)
        elif cmd.kind in ("approve_job", "deny_job"):
            job = jobs.get(cmd.job_id)
            if (job is None or job.outcome is not None or not job.spec.needs_approval
                    or job.approved):
                return
            if cmd.kind == "approve_job":
                job.approved = True
            else:
                job.outcome = "failed"
                self._propagate_failure(jobs)

    @staticmethod
    def _propagate_failure(jobs: dict[str, _Job]) -> None:
        # Solve the dependency consequences to a fixed point. This also handles
        # diamonds and specs that list jobs in reverse dependency order.
        while blocked := [job for job in jobs.values() if job.outcome is None and
                          any(jobs[dep].outcome in ("failed", "cancelled")
                              for dep in job.spec.depends_on)]:
            for job in blocked:
                job.outcome = "failed"

    def _observe(self, event: RunnerEvent) -> None:
        execution = self._executions.get(event.exec_id)
        if execution is None:
            return
        job = execution.job
        if job.outcome is not None and event.kind != "stopped":
            # Withdrawn runners retain custody even when the late report and
            # withdrawal both arrived before the next physical stop pass.
            return
        if event.kind in ("started", "progress"):
            execution.heard_at = max(execution.heard_at, min(event.time_s, self._now))
            return
        if event.kind not in ("completed", "failed", "stopped"):
            return

        del self._executions[event.exec_id]
        if job.outcome is not None:
            return  # Released physical custody without changing a settled job.
        if event.kind == "completed":
            job.outcome, job.artifact = "succeeded", event.artifact
            key = job.spec.cache_key
            if key is not None and event.artifact is not None:
                self._cache[key] = event.artifact
        elif (event.kind != "failed" or event.error != "transient"
              or job.attempts >= _MAX_ATTEMPTS):
            job.outcome = "failed"
            self._propagate_failure(self._plans[execution.run_id])
        # Otherwise the job has no conclusion: it is eligible for another attempt.

    def _reconcile_stops(self) -> None:
        for exec_id, execution in self._executions.items():
            job = execution.job
            if job.outcome is None and self._now - execution.heard_at >= _SILENCE_SECONDS:
                job.outcome = "failed"
                self._propagate_failure(self._plans[execution.run_id])
            if job.outcome is not None and not execution.stopping:
                execution.stopping = True
                self._world.stop_runner(exec_id)

    def _running_jobs(self) -> set[tuple[str, str]]:
        return {(entry.run_id, entry.job.spec.job_id) for entry in self._executions.values()}

    def _eligible(self, running: set[tuple[str, str]]):
        for run_id, jobs in self._plans.items():
            for job in jobs.values():
                spec = job.spec
                if (job.outcome is None and (run_id, spec.job_id) not in running
                        and (not spec.needs_approval or job.approved)
                        and all(jobs[dep].outcome == "succeeded" for dep in spec.depends_on)):
                    yield run_id, job

    def _reconcile_launches(self) -> None:
        running = self._running_jobs()
        # Settle logical hits before considering physical contention. A hit can
        # uncover a whole chain of additional hits, even in a full runner pool.
        while True:
            eligible = list(self._eligible(running))
            hits = [job for _, job in eligible if job.spec.cache_key in self._cache]
            if not hits:
                break
            for job in hits:
                job.outcome, job.artifact = "succeeded", self._cache[job.spec.cache_key]

        groups = {entry.job.spec.concurrency_group for entry in self._executions.values()}
        keys = {entry.job.spec.cache_key for entry in self._executions.values()}
        for run_id, job in eligible:
            if len(self._executions) >= self._world.max_concurrent_runners:
                break
            spec = job.spec
            group, key = spec.concurrency_group, spec.cache_key
            if (group is not None and group in groups) or (key is not None and key in keys):
                continue
            exec_id = self._world.start_runner(run_id, spec.job_id, cache_key=key)
            self._executions[exec_id] = _Execution(run_id, job, self._now)
            job.attempts += 1
            groups.add(group)
            keys.add(key)

    @property
    def runs(self) -> dict[str, dict[str, dict[str, str]]]:
        running = self._running_jobs()
        snapshot = {}
        for run_id, jobs in self._plans.items():
            snapshot[run_id] = statuses = {}
            for job_id, job in jobs.items():
                if job.outcome is not None:
                    status = job.outcome
                elif (run_id, job_id) in running:
                    status = "running"
                elif job.spec.needs_approval and not job.approved:
                    status = "awaiting_approval"
                else:
                    status = "queued"
                statuses[job_id] = {"status": status}
                if status == "succeeded" and job.artifact is not None:
                    statuses[job_id]["artifact"] = job.artifact
        return snapshot
