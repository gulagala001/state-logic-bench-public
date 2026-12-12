"""The model feed, tool service and conversation UI, all on one asyncio loop."""

from collections.abc import AsyncIterable
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ToolCall:
    key: str  # stable across retries within this turn, not across turns
    sensitive: bool


Feed = AsyncIterable[str | ToolCall]  # text deltas and tool requests in model order


class World(Protocol):
    async def approve(self, turn: str, call: ToolCall) -> bool:
        """Wait for the human; the approval service raises TimeoutError on expiry."""
        ...

    async def invoke(self, turn: str, call: ToolCall) -> str:
        """Run the physical tool. May raise, or return a final result during cancellation."""
        ...

    def emit(self, turn: str, text: str) -> None:
        """Publish a model delta or successful tool result verbatim to the UI."""
        ...

    def finish(self, turn: str, outcome: str) -> None:
        """Terminal UI receipt: 'complete', 'incomplete' (missing work), or 'cancelled'."""
        ...


class Controller(Protocol):
    """User commands arrive in order; the model and tools need not be idle between them."""

    def __init__(self, world: World) -> None: ...

    async def start(self, turn: str, feed: Feed) -> None:
        """Accept a fresh turn ID and return without waiting for its answer. Replaces prior work."""
        ...

    async def cancel(self, turn: str) -> None:
        """Stop the named turn, if still current, before acknowledging the command."""
        ...
