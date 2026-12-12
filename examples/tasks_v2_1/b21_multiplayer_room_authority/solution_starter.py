"""Design the multiplayer room authority described in prompt.md."""

from contract import ConnectionEvent, PlayerEvent, WorldBackend


class MultiplayerRoomController:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world

    def on_player_event(self, event: PlayerEvent) -> None:
        raise NotImplementedError

    def on_connection_event(self, event: ConnectionEvent) -> None:
        raise NotImplementedError

    def on_clock_tick(self, now_s: float) -> None:
        raise NotImplementedError
