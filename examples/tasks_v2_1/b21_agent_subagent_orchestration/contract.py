"""External inputs, physical worker operations, and the contestant entry point."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class UserMessage:
    """One user communication, identified by msg_id across deliveries."""

    time_s: float
    msg_id: str
    kind: str
    text: str
    topic: str | None = None
    topics: tuple[str, ...] = ()
    ref_worker_label: str | None = None
    answer: str | None = None


@dataclass(frozen=True)
class WorkerEvent:
    """Physical report: started, progress, need_input, completed, failed, or stopped."""

    time_s: float
    worker_id: str
    kind: str
    text: str = ""
    question: str | None = None
    result: str | None = None
    error: str | None = None


class WorldBackend(Protocol):
    @property
    def max_concurrent_workers(self) -> int: ...

    def now(self) -> float:
        """Monotonic simulation time in seconds."""
        ...

    def spawn_worker(self, topic: str, instruction: str, *, key: str | None = None) -> str:
        """Launch a physical worker and return its ID. A full pool refuses a launch."""
        ...

    def send_to_worker(self, worker_id: str, message: str) -> None: ...

    def stop_worker(self, worker_id: str, *, graceful: bool = True) -> None:
        """Release the slot. One already in-flight event may still arrive."""
        ...

    def reply_to_user(self, text: str, *, kind: str, facts: dict[str, Any] | None = None) -> None:
        """Reply kinds: ack, status, clarification_request, answer, summary, alert."""
        ...


class SubagentOrchestrator(Protocol):
    def __init__(self, world: WorldBackend) -> None: ...

    def on_user_message(self, msg: UserMessage) -> None: ...

    def on_worker_event(self, event: WorkerEvent) -> None: ...

    def on_clock_tick(self, now_s: float) -> None: ...
