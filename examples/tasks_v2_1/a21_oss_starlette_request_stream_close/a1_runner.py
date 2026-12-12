"""Observe the pinned Starlette tree through ASGI on AnyIO's asyncio backend.

Hold only started request readers until the observation point so neither
reference counting nor the event loop's finalizer can mask an early exit.
"""
from __future__ import annotations

import inspect
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response


def http_scope():
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/upload",
        "raw_path": b"/upload", "query_string": b"", "headers": [],
        "server": ("testserver", 80), "client": ("127.0.0.1", 1234),
    }


def chunk(body, more):
    return {"type": "http.request", "body": body, "more_body": more}


DISCONNECT = {"type": "http.disconnect"}


class Exchange:
    def __init__(self, *messages):
        self.pending = list(messages)
        self.sent = []
        self.receives = 0

    async def receive(self):
        self.receives += 1
        assert self.pending, "unexpected read from the transport"
        return self.pending.pop(0)

    async def send(self, message):
        self.sent.append(message)

    async def run(self, app):
        await app(http_scope(), self.receive, self.send)

    def assert_response(self, body):
        start, *data = self.sent
        assert start["type"] == "http.response.start" and start["status"] == 200
        assert data and all(message["type"] == "http.response.body" for message in data)
        assert all(message.get("more_body", False) for message in data[:-1])
        assert not data[-1].get("more_body", False)
        assert b"".join(message.get("body", b"") for message in data) == body


@asynccontextmanager
async def observe_readers():
    hooks = sys.get_asyncgen_hooks()
    readers = []

    def firstiter(reader):
        if reader.ag_code is Request.stream.__code__:
            readers.append(reader)
        if hooks.firstiter is not None:
            hooks.firstiter(reader)

    sys.set_asyncgen_hooks(firstiter=firstiter, finalizer=hooks.finalizer)
    try:
        yield readers
    finally:
        sys.set_asyncgen_hooks(*hooks)
        for reader in readers:
            await reader.aclose()


def reader_outcome(readers, count):
    assert len(readers) == count, "unexpected number of started native request readers"
    states = {inspect.getasyncgenstate(reader) for reader in readers}
    if states == {inspect.AGEN_CLOSED}:
        return "READER_CLOSED"
    assert states == {inspect.AGEN_SUSPENDED}, states
    return "READER_SUSPENDED"


async def passthrough(request, call_next):
    return await call_next(request)


def one_receive_app(expected):
    async def app(scope, receive, send):
        assert await receive() == expected
        await Response(b"accepted")(scope, receive, send)

    return app


async def forward_prefix_then_reply():
    first, tail = chunk(b"prefix", True), chunk(b"tail", False)
    exchange = Exchange(first, tail)
    async with observe_readers() as readers:
        await exchange.run(BaseHTTPMiddleware(one_receive_app(first), passthrough))
        assert exchange.pending == [tail]
        exchange.assert_response(b"accepted")
        return reader_outcome(readers, 1)


async def forward_last_nonempty():
    last = chunk(b"done", False)
    exchange = Exchange(last)
    async with observe_readers() as readers:
        await exchange.run(BaseHTTPMiddleware(one_receive_app(last), passthrough))
        assert exchange.receives == 1
        exchange.assert_response(b"accepted")
        return reader_outcome(readers, 1)


async def forward_empty_upload():
    empty = chunk(b"", False)
    exchange = Exchange(empty)
    async with observe_readers() as readers:
        await exchange.run(BaseHTTPMiddleware(one_receive_app(empty), passthrough))
        assert exchange.receives == 1
        exchange.assert_response(b"accepted")
        return reader_outcome(readers, 1)


async def stacked_forward_then_error():
    first, tail = chunk(b"prefix", True), chunk(b"tail", False)
    exchange = Exchange(first, tail)
    error = RuntimeError("upload handler stopped")

    async def endpoint(scope, receive, send):
        assert await receive() == first
        raise error

    async with observe_readers() as readers:
        app = BaseHTTPMiddleware(BaseHTTPMiddleware(endpoint, passthrough), passthrough)
        try:
            await exchange.run(app)
        except RuntimeError as exc:
            assert exc is error
        else:
            raise AssertionError("expected the original application error")
        assert not exchange.sent and exchange.pending == [tail]
        return reader_outcome(readers, 2)


async def replay_cached_body():
    exchange = Exchange(chunk(b"up", True), chunk(b"load", False))

    async def buffer(request, call_next):
        assert await request.body() == b"upload"
        return await call_next(request)

    async with observe_readers() as readers:
        await exchange.run(BaseHTTPMiddleware(one_receive_app(chunk(b"upload", False)), buffer))
        assert exchange.receives == 2 and reader_outcome(readers, 1) == "READER_CLOSED"
        exchange.assert_response(b"accepted")
    return "CACHED_BODY_REPLAYED"


async def forward_after_stream_drained():
    exchange = Exchange(chunk(b"up", True), chunk(b"load", False))

    async def drain(request, call_next):
        assert [data async for data in request.stream()] == [b"up", b"load", b""]
        return await call_next(request)

    async with observe_readers() as readers:
        await exchange.run(BaseHTTPMiddleware(one_receive_app(chunk(b"", False)), drain))
        assert exchange.receives == 2 and reader_outcome(readers, 1) == "READER_CLOSED"
        exchange.assert_response(b"accepted")
    return "EMPTY_END_FORWARDED"


async def disconnect_during_forward():
    exchange = Exchange(DISCONNECT)

    async def endpoint(scope, receive, send):
        assert await receive() == DISCONNECT
        assert await receive() == DISCONNECT
        await Response(b"disconnected")(scope, receive, send)

    async with observe_readers() as readers:
        await exchange.run(BaseHTTPMiddleware(endpoint, passthrough))
        assert exchange.receives == 1 and reader_outcome(readers, 1) == "READER_CLOSED"
        exchange.assert_response(b"disconnected")
    return "DISCONNECT_FORWARDED"


async def cancelled_forward():
    exchange = Exchange()
    receive_entered = anyio.Event()
    read_unwound = anyio.Event()
    cancel_fired = anyio.Event()

    async def stalled_receive():
        receive_entered.set()
        try:
            await anyio.sleep_forever()
        finally:
            read_unwound.set()

    async def endpoint(scope, receive, send):
        with anyio.CancelScope() as read_scope:
            async with anyio.create_task_group() as group:
                async def cancel_pending_read():
                    await receive_entered.wait()
                    cancel_fired.set()
                    read_scope.cancel()

                group.start_soon(cancel_pending_read)
                await receive()
                raise AssertionError("stalled receive unexpectedly returned")
        assert read_scope.cancel_called and read_scope.cancelled_caught
        await Response(b"cancelled")(scope, receive, send)

    async with observe_readers() as readers:
        app = BaseHTTPMiddleware(endpoint, passthrough)
        await app(http_scope(), stalled_receive, exchange.send)
        assert cancel_fired.is_set() and read_unwound.is_set()
        assert reader_outcome(readers, 1) == "READER_CLOSED"
        exchange.assert_response(b"cancelled")
    return "RECEIVE_CANCELLED"


async def buffer_body_twice():
    exchange = Exchange(chunk(b"up", True), chunk(b"load", False))
    request = Request(http_scope(), exchange.receive)
    async with observe_readers() as readers:
        assert await request.body() == b"upload"
        assert await request.body() == b"upload"
        assert exchange.receives == 2 and reader_outcome(readers, 1) == "READER_CLOSED"
    return "BODY_CACHED"


async def main():
    probes = (
        forward_prefix_then_reply, forward_last_nonempty, forward_empty_upload,
        stacked_forward_then_error, replay_cached_body, forward_after_stream_drained,
        disconnect_during_forward, cancelled_forward, buffer_body_twice,
    )
    outcomes = {}
    for probe in probes:
        with anyio.fail_after(5):
            outcomes[probe.__name__] = await probe()
    print(json.dumps(outcomes, sort_keys=True))


if __name__ == "__main__":
    assert Path(starlette.__file__).resolve().is_relative_to(Path.cwd().resolve() / "starlette")
    anyio.run(main, backend="asyncio")
