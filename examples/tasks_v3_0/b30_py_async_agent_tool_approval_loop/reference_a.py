"""One short-lived mailbox actor per turn. Only its consumer writes to the UI."""

import asyncio
from collections.abc import AsyncIterator

from contract import Feed, ToolCall, World


_EOF = object()


async def _pull(stream: AsyncIterator[str | ToolCall]):
    return await anext(stream, _EOF)


class _Turn:
    def __init__(self, world: World, turn: str):
        self.world = world
        self.turn = turn
        self.stopping = False
        self.inbox = asyncio.Queue()
        self.pending = set()

    def _launch(self, coroutine):
        job = asyncio.create_task(coroutine)
        self.pending.add(job)
        job.add_done_callback(self.inbox.put_nowait)
        return job

    def interrupt(self):
        if not self.stopping:
            # Fence late returns *before* delivering cancellation to services.
            self.stopping = True
            for job in self.pending:
                job.cancel()
            self.inbox.put_nowait(None)  # wake a consumer waiting for a completion

    async def _tool(self, call: ToolCall) -> str | None:
        if call.sensitive and not await self.world.approve(self.turn, call):
            return None
        if self.stopping:  # even a late affirmative decision cannot authorize work
            return None
        return await self.world.invoke(self.turn, call)

    async def run(self, feed: Feed):
        seen = set()
        incomplete = False
        try:
            # A command may retire us before our first time slice. In that
            # case close an already-open feed, but do not open a new iterator.
            stream = feed if self.stopping else aiter(feed)
        except (Exception, asyncio.CancelledError):
            stream = None
            incomplete = True

        # At most one pull is outstanding. A fast feed cannot grow the mailbox
        # without bound or run ahead of the actor to request now-obsolete work.
        if stream is not None and not self.stopping:
            reader = self._launch(_pull(stream))
        while self.pending and not self.stopping:
            job = await self.inbox.get()
            if self.stopping:
                break
            self.pending.remove(job)
            try:
                value = job.result()
            except (Exception, asyncio.CancelledError):
                incomplete = True
                continue  # remaining tools and a healthy feed are independent

            if job is reader:
                if value is _EOF:
                    continue
                if isinstance(value, str):
                    self.world.emit(self.turn, value)
                elif value.key not in seen:
                    seen.add(value.key)  # reserve before asking or invoking
                    self._launch(self._tool(value))
                reader = self._launch(_pull(stream))
            elif value is None:
                incomplete = True
            else:
                self.world.emit(self.turn, value)

        if self.pending:
            # interrupt() has cancelled every job. Join even those whose
            # service catches cancellation and returns one last value.
            await asyncio.gather(*self.pending, return_exceptions=True)
            self.pending.clear()
        close = getattr(stream, "aclose", None)
        if close is not None:
            try:
                await close()  # never close concurrently with an in-flight pull
            except (Exception, asyncio.CancelledError):
                incomplete = True
        outcome = "incomplete" if incomplete else "complete"
        self.world.finish(self.turn, "cancelled" if self.stopping else outcome)


class AgentLoop:
    def __init__(self, world: World):
        self._world = world
        self._commands = asyncio.Lock()
        self._actor = None
        self._runner = None

    async def _serve(self, actor, feed):
        try:
            await actor.run(feed)
        finally:
            self._actor = self._runner = None

    async def _retire(self):
        if self._actor is not None:
            self._actor.interrupt()
            await asyncio.shield(self._runner)

    async def start(self, turn: str, feed: Feed) -> None:
        async with self._commands:
            await self._retire()
            actor = self._actor = _Turn(self._world, turn)
            self._runner = asyncio.create_task(self._serve(actor, feed))

    async def cancel(self, turn: str) -> None:
        async with self._commands:
            if self._actor is not None and self._actor.turn == turn:
                await self._retire()
