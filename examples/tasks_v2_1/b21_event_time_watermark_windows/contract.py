"""Partition feed, virtual clock, and downstream sinks."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Event:
    source_id: str
    event_id: str
    event_time_ms: int
    value: int


@dataclass(frozen=True)
class SourceSignal:
    source_id: str
    progress_ms: int | None = None
    idle: bool = False


class WorldBackend(Protocol):
    window_width_ms: int

    def now_ms(self) -> int:
        """Current virtual arrival time, not event time."""
        ...

    def emit_window_result(self, start_ms: int, count: int, total: int) -> None: ...

    def emit_late_event(self, event: Event) -> None: ...


class WindowController(Protocol):
    def __init__(self, world: WorldBackend) -> None: ...
    def on_source_change(self, source_id: str, connected: bool) -> None: ...
    def on_source_signal(self, signal: SourceSignal) -> None: ...
    def on_event(self, event: Event) -> None: ...
    def on_clock_tick(self, now_ms: int) -> None: ...
