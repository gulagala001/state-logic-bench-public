"""Design the incident router described in prompt.md."""

from contract import AlertSignal, ResponderAction, ShiftUpdate, WorldBackend


class IncidentRouter:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world

    def on_alert(self, signal: AlertSignal) -> None:
        raise NotImplementedError

    def on_responder_action(self, action: ResponderAction) -> None:
        raise NotImplementedError

    def on_shift_update(self, update: ShiftUpdate) -> None:
        raise NotImplementedError

    def on_clock_tick(self, now_s: float) -> None:
        raise NotImplementedError
