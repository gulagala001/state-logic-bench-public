"""Design the download mechanism described in prompt.md."""

from contract import EnvironmentEvent, TransferEvent, UserCommand, WorldBackend


class DownloadManager:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world

    def on_user_command(self, cmd: UserCommand) -> None:
        raise NotImplementedError

    def on_transfer_event(self, event: TransferEvent) -> None:
        raise NotImplementedError

    def on_environment_event(self, event: EnvironmentEvent) -> None:
        raise NotImplementedError

    def on_clock_tick(self, now_s: float) -> None:
        raise NotImplementedError
