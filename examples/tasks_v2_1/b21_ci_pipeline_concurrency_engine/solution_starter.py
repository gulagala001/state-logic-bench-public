"""Design the CI pipeline mechanism described in prompt.md."""

from contract import OperatorCommand, PipelineTrigger, RunnerEvent, WorldBackend


class PipelineController:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world

    def on_trigger(self, trigger: PipelineTrigger) -> None:
        raise NotImplementedError

    def on_operator_command(self, cmd: OperatorCommand) -> None:
        raise NotImplementedError

    def on_runner_event(self, event: RunnerEvent) -> None:
        raise NotImplementedError

    def on_clock_tick(self, now_s: float) -> None:
        raise NotImplementedError
