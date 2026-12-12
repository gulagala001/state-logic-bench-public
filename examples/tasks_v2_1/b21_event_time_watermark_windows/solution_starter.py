"""Design the event-time window mechanism described in prompt.md."""

from contract import Event, SourceSignal, WorldBackend


class WindowController:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world

    def on_source_change(self, source_id: str, connected: bool) -> None:
        raise NotImplementedError

    def on_source_signal(self, signal: SourceSignal) -> None:
        raise NotImplementedError

    def on_event(self, event: Event) -> None:
        raise NotImplementedError

    def on_clock_tick(self, now_ms: int) -> None:
        raise NotImplementedError
