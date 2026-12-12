"""Implement the chat client described in prompt.md."""

from contract import Feed, World


class AgentLoop:
    def __init__(self, world: World) -> None:
        self.world = world

    async def start(self, turn: str, feed: Feed) -> None:
        raise NotImplementedError

    async def cancel(self, turn: str) -> None:
        raise NotImplementedError
