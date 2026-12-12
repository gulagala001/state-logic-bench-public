"""Candidate side of the asyncio port transport. No cases or grading logic here."""

import asyncio
import itertools
import json
import os
import sys
from collections import deque
from pathlib import Path


def send(*frame):
    wire.write(json.dumps(frame, allow_nan=False, separators=(",", ":")) + "\n")
    wire.flush()


class Ports:
    def __init__(self):
        self.ids = itertools.count(1)
        self.pending = {}

    async def request(self, op, turn, *args):
        ident = next(self.ids)
        future = self.pending[ident] = asyncio.get_running_loop().create_future()
        try:
            send("port", ident, op, turn, *args)
            while True:
                try:
                    status, value = await asyncio.shield(future)
                    break
                except asyncio.CancelledError:
                    # Cancel the actual remote operation, not just our local
                    # waiter. It can take time to stop or return a late value.
                    send("abort", ident)
            if status == "timeout":
                raise TimeoutError(value)
            if status == "error":
                raise RuntimeError(value)
            if status == "cancelled":
                raise asyncio.CancelledError
            return value
        finally:
            del self.pending[ident]

    async def approve(self, turn, call):
        return await self.request("approve", turn, call.key)

    async def invoke(self, turn, call):
        return await self.request("invoke", turn, call.key)

    def emit(self, turn, text):
        send("emit", turn, text)

    def finish(self, turn, outcome):
        send("finish", turn, outcome)


class Feed:
    def __init__(self, ports, turn, on_buffered_pull):
        self.ports, self.turn = ports, turn
        self.on_buffered_pull = on_buffered_pull
        self.buffered = deque()

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.buffered:
            value = await self.ports.request("read", self.turn)
            if not isinstance(value, dict):
                if value is None:
                    raise StopAsyncIteration
                return ToolCall(*value) if isinstance(value, list) else value
            self.buffered.extend(value["buffered"])
        # Report delivery without awaiting a round trip for locally queued items.
        value = self.buffered.popleft()
        send("pull", self.turn)
        self.on_buffered_pull(self.turn)
        return ToolCall(*value) if isinstance(value, list) else value


async def main():
    reader = asyncio.StreamReader()
    loop = asyncio.get_running_loop()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    ports = Ports()
    agent = None

    async def command(op, turn):
        nonlocal agent
        send("begin")
        try:
            if agent is None:
                agent = AgentLoop(ports)
            if op == "start":
                await agent.start(turn, Feed(ports, turn, on_buffered_pull))
            else:
                await agent.cancel(turn)
        except (Exception, asyncio.CancelledError) as exc:
            send("error", f"{type(exc).__name__}: {exc}"[:400])
        else:
            send("ack")

    command_task = None
    armed = None

    def submit(op, turn):
        nonlocal command_task
        if command_task is not None and not command_task.done():
            raise ValueError("overlapping user commands")
        command_task = asyncio.create_task(command(op, turn))

    def on_buffered_pull(turn):
        nonlocal armed
        if armed is not None and armed[1] == turn:
            op, target = armed
            armed = None
            submit(op, target)

    send("ready")
    while line := await reader.readline():
        frame = json.loads(line)
        if frame[0] == "command":
            # Keep servicing reads, approval decisions and cancellations while
            # a command waits for real background operations to drain.
            _, op, turn, after_buffered_pull = frame
            if after_buffered_pull:
                armed = (op, turn)
            else:
                submit(op, turn)
        elif frame[0] == "sync":
            send("synced")
        else:
            _, ident, status, value = frame
            ports.pending[ident].set_result((status, value))


if __name__ == "__main__":
    # Reserve the protocol pipe before importing the submission. Even low-level
    # writes to stdout (or writes by a subprocess) go to the diagnostic stream.
    wire = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from contract import ToolCall
        from solution import AgentLoop
        if not isinstance(AgentLoop, type) or not all(callable(getattr(AgentLoop, op, None))
                                                     for op in ("start", "cancel")):
            raise TypeError("expected an AgentLoop class with start and cancel commands")
    except BaseException as exc:
        send("invalid", f"{type(exc).__name__}: {exc}"[:400])
    else:
        asyncio.run(main())
