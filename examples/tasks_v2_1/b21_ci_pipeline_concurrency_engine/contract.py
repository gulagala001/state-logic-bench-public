"""External CI inputs, physical runner operations, and the contestant entry point."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class JobSpec:
    job_id: str
    depends_on: tuple[str, ...] = ()
    concurrency_group: str | None = None
    cancel_in_progress: bool = False
    cache_key: str | None = None
    needs_approval: bool = False


@dataclass(frozen=True)
class PipelineTrigger:
    time_s: float
    trigger_id: str
    run_id: str
    jobs: tuple[JobSpec, ...]


@dataclass(frozen=True)
class OperatorCommand:
    """Operator input: cancel_run, approve_job, deny_job, drain, or resume_accepting."""

    time_s: float
    cmd_id: str
    kind: str
    run_id: str | None = None
    job_id: str | None = None
    approved: bool | None = None


@dataclass(frozen=True)
class RunnerEvent:
    """Physical report: started, progress, completed, failed, or stopped.

    Execution IDs identify attempts, not jobs. A normal terminal report
    releases the runner; after a stop request only stopped confirms exit.
    """

    time_s: float
    exec_id: str
    kind: str
    artifact: str | None = None
    error: str | None = None


class WorldBackend(Protocol):
    @property
    def max_concurrent_runners(self) -> int: ...

    def now(self) -> float:
        """Monotonic simulation time in seconds."""
        ...

    def start_runner(self, run_id: str, job_id: str, *, cache_key: str | None = None) -> str:
        """Launch a physical runner and return its execution ID. A full pool refuses a launch."""
        ...

    def stop_runner(self, exec_id: str) -> None:
        """Request termination. The runner may still be alive until its stopped report."""
        ...

    def emit_pipeline_state(self, runs: dict[str, dict[str, Any]]) -> None:
        """Publish an operator-facing snapshot of pipeline jobs."""
        ...


class PipelineController(Protocol):
    def __init__(self, world: WorldBackend) -> None: ...

    def on_trigger(self, trigger: PipelineTrigger) -> None: ...

    def on_operator_command(self, cmd: OperatorCommand) -> None: ...

    def on_runner_event(self, event: RunnerEvent) -> None: ...

    def on_clock_tick(self, now_s: float) -> None: ...
