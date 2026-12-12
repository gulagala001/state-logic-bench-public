"""Design the subagent mechanism described in prompt.md."""

from contract import UserMessage, WorkerEvent, WorldBackend


class SubagentOrchestrator:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world

    def on_user_message(self, msg: UserMessage) -> None:
        raise NotImplementedError

    def on_worker_event(self, event: WorkerEvent) -> None:
        raise NotImplementedError

    def on_clock_tick(self, now_s: float) -> None:
        raise NotImplementedError
