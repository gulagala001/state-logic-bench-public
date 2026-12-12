"""One structured task tree per turn. The current generation owns UI output."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from contract import Feed, ToolCall, World


class _Generation:
    def __init__(self, turn: str) -> None:
        self.turn = turn
        self.owner: asyncio.Task[None]
        self.in_group = False
        self.incomplete = False


class AgentLoop:
    def __init__(self, world: World) -> None:
        self._world = world
        self._current: _Generation | None = None
        self._commands = asyncio.Lock()

    async def start(self, turn: str, feed: Feed) -> None:
        async with self._commands:
            if self._current is not None:
                await self._retire(self._current)
            gen = self._current = _Generation(turn)
            gen.owner = asyncio.create_task(self._own(gen, feed))

    async def cancel(self, turn: str) -> None:
        async with self._commands:
            gen = self._current
            if gen is not None and gen.turn == turn:
                await self._retire(gen)

    async def _retire(self, gen: _Generation) -> None:
        self._current = None  # Revoke before any child gets its cancellation.
        if gen.in_group:
            gen.owner.cancel()
        # Don't cancel an owner before its first instruction, or interrupt its
        # async iterator cleanup. In either case it will see the revoked token.
        await gen.owner

    async def _own(self, gen: _Generation, feed: Feed) -> None:
        try:
            stream = aiter(feed)
            try:
                if self._current is gen:
                    gen.in_group = True
                    async with asyncio.TaskGroup() as group:
                        group.create_task(self._read(gen, stream, group))
            finally:
                gen.in_group = False
                # An async generator may have *yielded* a last item in response
                # to cancellation. It is suspended, not necessarily closed.
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
        except asyncio.CancelledError:
            outcome = "cancelled"
        except Exception:
            outcome = "incomplete"
        else:
            outcome = "incomplete" if gen.incomplete else "complete"

        if self._current is gen:
            self._current = None
        else:
            outcome = "cancelled"
        self._world.finish(gen.turn, outcome)

    async def _read(self, gen: _Generation, stream: AsyncIterator[str | ToolCall],
                    group: asyncio.TaskGroup) -> None:
        seen: set[str] = set()
        while self._current is gen:
            try:
                item = await anext(stream)
            except StopAsyncIteration:
                return
            except asyncio.CancelledError:
                gen.incomplete = True
                raise
            except Exception:
                gen.incomplete = True
                return  # Already admitted tools still belong to the group.
            if self._current is not gen:
                return
            if isinstance(item, str):
                self._world.emit(gen.turn, item)
            elif item.key not in seen:
                seen.add(item.key)  # Admission is final, not conditional on success.
                group.create_task(self._tool(gen, item))
            # An always-ready feed must not monopolize the loop.
            await asyncio.sleep(0)

    async def _tool(self, gen: _Generation, call: ToolCall) -> None:
        if self._current is not gen:
            return
        try:
            if call.sensitive:
                allowed = await self._world.approve(gen.turn, call)
                if not allowed:
                    gen.incomplete = True
                    return
                if self._current is not gen:
                    return
            result = await self._world.invoke(gen.turn, call)
        except asyncio.CancelledError:
            gen.incomplete = True
            raise
        except Exception:  # Includes approval expiry. A sibling can still succeed.
            gen.incomplete = True
        else:
            if self._current is gen:
                self._world.emit(gen.turn, result)
