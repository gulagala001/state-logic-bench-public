"""Implement the coordinator described in prompt.md."""

from collections.abc import Mapping

from contract import BuildWorld


class BuildController:
    def __init__(self, world: BuildWorld) -> None:
        self.world = world

    def build(self, targets: tuple[str, ...]) -> Mapping[str, str | None]:
        raise NotImplementedError
