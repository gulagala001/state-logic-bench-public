"""Observe the pinned AnyIO tree on asyncio, without installing it or using plugins.

Run from the materialized workspace with its src directory on PYTHONPATH.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

import anyio


PAYLOAD = "payload"
Observation = str | None | type[Exception]


@asynccontextmanager
async def blocked_call(
    operation: Callable[[], Awaitable[str | None]],
) -> AsyncIterator[list[Observation]]:
    observations: list[Observation] = []

    async def call() -> None:
        try:
            observations.append(await operation())
        except (anyio.ClosedResourceError, anyio.BrokenResourceError, anyio.EndOfStream) as exc:
            observations.append(type(exc))

    async with anyio.create_task_group() as group:
        group.start_soon(call)
        await anyio.wait_all_tasks_blocked()
        assert not observations, "operation should start out blocked"
        try:
            yield observations
        finally:
            # A still-blocked base operation must not keep the probe alive.
            group.cancel_scope.cancel()


async def sole_receive_local_close() -> str:
    send, receive = anyio.create_memory_object_stream[str](0)
    with send, receive:
        async with blocked_call(receive.receive) as observations:
            await receive.aclose()
            await anyio.wait_all_tasks_blocked()
            if not observations:
                return "STILL_BLOCKED"
            assert observations == [anyio.ClosedResourceError]
            return "CLOSED_RESOURCE"


async def sole_send_local_close() -> str:
    send, receive = anyio.create_memory_object_stream[str](1)
    with send, receive:
        send.send_nowait("already buffered")
        async with blocked_call(partial(send.send, PAYLOAD)) as observations:
            send.close()
            await anyio.wait_all_tasks_blocked()
            if not observations:
                return "STILL_BLOCKED"
            assert observations == [anyio.ClosedResourceError]
            return "CLOSED_RESOURCE"


async def receive_clone_close_then_send() -> str:
    send, receive = anyio.create_memory_object_stream[str](1)
    sibling = receive.clone()
    with send, receive, sibling:
        async with blocked_call(receive.receive) as observations:
            receive.close()
            send.send_nowait(PAYLOAD)
            await anyio.wait_all_tasks_blocked()
            try:
                item = sibling.receive_nowait()
            except anyio.WouldBlock:
                assert observations == [PAYLOAD]
                return "CLOSED_RECEIVE_GOT_ITEM"
            assert item == PAYLOAD and observations == [anyio.ClosedResourceError]
            return "LIVE_RECEIVE_GOT_ITEM"


async def send_clone_close_then_receive() -> str:
    send, receive = anyio.create_memory_object_stream[str](0)
    sibling = send.clone()
    with send, receive, sibling:
        async with blocked_call(partial(send.send, PAYLOAD)) as observations:
            send.close()
            delivered = False
            try:
                item = receive.receive_nowait()
            except anyio.WouldBlock:
                pass
            else:
                assert item == PAYLOAD
                delivered = True
            await anyio.wait_all_tasks_blocked()
            if delivered:
                assert observations == [None]
                return "CLOSED_SEND_DELIVERED_ITEM"
            assert observations == [anyio.ClosedResourceError]
            return "CLOSED_SEND_WITHDREW_ITEM"


async def last_send_close() -> str:
    send, receive = anyio.create_memory_object_stream[str](0)
    with send, receive:
        async with blocked_call(receive.receive) as observations:
            send.close()
            await anyio.wait_all_tasks_blocked()
            assert observations == [anyio.EndOfStream]
            return "END_OF_STREAM"


async def last_receive_close() -> str:
    send, receive = anyio.create_memory_object_stream[str](0)
    with send, receive:
        async with blocked_call(partial(send.send, PAYLOAD)) as observations:
            await receive.aclose()
            await anyio.wait_all_tasks_blocked()
            assert observations == [anyio.BrokenResourceError]
            return "BROKEN_RESOURCE"


async def nonfinal_send_close() -> str:
    send, receive = anyio.create_memory_object_stream[str](0)
    sibling = send.clone()
    with send, receive, sibling:
        async with blocked_call(receive.receive) as observations:
            send.close()
            await anyio.wait_all_tasks_blocked()
            assert not observations
            sibling.send_nowait(PAYLOAD)
            await anyio.wait_all_tasks_blocked()
            assert observations == [PAYLOAD]
            return "PEER_STAYED_USABLE"


async def nonfinal_receive_close() -> str:
    send, receive = anyio.create_memory_object_stream[str](0)
    sibling = receive.clone()
    with send, receive, sibling:
        async with blocked_call(partial(send.send, PAYLOAD)) as observations:
            receive.close()
            await anyio.wait_all_tasks_blocked()
            assert not observations
            assert sibling.receive_nowait() == PAYLOAD
            await anyio.wait_all_tasks_blocked()
            assert observations == [None]
            return "PEER_STAYED_USABLE"


async def send_committed_before_local_close() -> str:
    send, receive = anyio.create_memory_object_stream[str](0)
    with send, receive:
        async with blocked_call(partial(send.send, PAYLOAD)) as observations:
            assert receive.receive_nowait() == PAYLOAD
            send.close()
            await anyio.wait_all_tasks_blocked()
            assert observations == [None]
            return "COMMITTED_TRANSFER_SUCCEEDED"


async def receive_committed_before_local_close() -> str:
    send, receive = anyio.create_memory_object_stream[str](0)
    with send, receive:
        async with blocked_call(receive.receive) as observations:
            send.send_nowait(PAYLOAD)
            receive.close()
            await anyio.wait_all_tasks_blocked()
            assert observations == [PAYLOAD]
            return "COMMITTED_TRANSFER_SUCCEEDED"


async def main() -> None:
    scenarios = (
        sole_receive_local_close,
        sole_send_local_close,
        receive_clone_close_then_send,
        send_clone_close_then_receive,
        last_send_close,
        last_receive_close,
        nonfinal_send_close,
        nonfinal_receive_close,
        send_committed_before_local_close,
        receive_committed_before_local_close,
    )
    outcomes = {}
    for scenario in scenarios:
        # Blocking checkpoints establish quiescence; the timeout is just a guard.
        with anyio.fail_after(5):
            outcomes[scenario.__name__] = await scenario()
    print(json.dumps(outcomes, sort_keys=True))


if __name__ == "__main__":
    assert Path(anyio.__file__).resolve().is_relative_to(Path.cwd().resolve() / "src" / "anyio")
    anyio.run(main, backend="asyncio")
