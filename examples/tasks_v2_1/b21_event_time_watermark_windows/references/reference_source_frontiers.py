"""Event-driven source frontiers and incremental window aggregates.

Checkpoints certify event time; leases measure arrival time. In particular,
receiving an event renews participation before any data-plane deduplication.
"""

from dataclasses import dataclass
from heapq import heappop, heappush

from contract import Event, SourceSignal, WorldBackend


SILENCE_MS = 30_000


@dataclass
class _Reader:
    last_heard: int
    participating: bool = True
    checkpoint: int | None = None

    def idle(self) -> None:
        self.participating = False
        self.checkpoint = None


class WindowController:
    def __init__(self, world: WorldBackend) -> None:
        self._world = world
        self._width = world.window_width_ms
        self._readers: dict[str, _Reader] = {}
        self._sealed_before: int | None = None
        self._seen: set[tuple[str, str]] = set()
        self._totals: dict[int, tuple[int, int]] = {}
        self._pending: list[int] = []

    def on_source_change(self, source_id: str, connected: bool) -> None:
        if connected:
            self._readers.setdefault(source_id, _Reader(self._world.now_ms()))
        else:
            self._readers.pop(source_id, None)
        self._advance()

    def _hear(self, reader: _Reader) -> None:
        reader.participating = True
        reader.last_heard = self._world.now_ms()

    def on_source_signal(self, signal: SourceSignal) -> None:
        reader = self._readers[signal.source_id]
        if signal.idle:
            reader.idle()
        else:
            self._hear(reader)
            if signal.progress_ms is not None:
                previous = reader.checkpoint
                if previous is None or signal.progress_ms > previous:
                    reader.checkpoint = signal.progress_ms
        self._advance()

    def on_event(self, event: Event) -> None:
        reader = self._readers[event.source_id]
        self._hear(reader)
        key = (event.source_id, event.event_id)
        if key in self._seen:
            return
        self._seen.add(key)
        start = event.event_time_ms // self._width * self._width
        if self._sealed_before is not None and start < self._sealed_before:
            self._world.emit_late_event(event)
            return
        if start not in self._totals:
            heappush(self._pending, start)
        count, total = self._totals.get(start, (0, 0))
        self._totals[start] = (count + 1, total + event.value)

    def on_clock_tick(self, now_ms: int) -> None:
        for reader in self._readers.values():
            if now_ms - reader.last_heard >= SILENCE_MS:
                reader.idle()
        self._advance()

    def _advance(self) -> None:
        progress = [reader.checkpoint for reader in self._readers.values() if reader.participating]
        if not progress or None in progress:
            return
        cut = min(progress) // self._width * self._width
        if self._sealed_before is not None and cut <= self._sealed_before:
            return
        self._sealed_before = cut
        while self._pending and self._pending[0] < cut:
            start = heappop(self._pending)
            count, total = self._totals.pop(start)
            self._world.emit_window_result(start, count, total)
