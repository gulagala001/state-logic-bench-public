"""Observe HTTP/1.1 behavior in the materialized Tornado checkout on asyncio."""
from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from pathlib import Path

import tornado
from tornado import httputil
from tornado.http1connection import HTTP1Connection, HTTP1ConnectionParameters
from tornado.httpserver import HTTPServer
from tornado.iostream import IOStream
from tornado.netutil import bind_sockets


HOST = "127.0.0.1"
START = b"GET /first HTTP/1.1\r\n"
END = b"Host: localhost\r\n\r\n"
POST = (
    b"POST /first HTTP/1.1\r\nHost: localhost\r\n"
    b"Expect: 100-continue\r\nContent-Length: 1\r\n\r\n"
)
BOUND = 1.0


def reply(request):
    payload = request.path.encode("ascii") + request.body
    request.connection.write_headers(
        httputil.ResponseStartLine("HTTP/1.1", 200, "OK"),
        httputil.HTTPHeaders({"Content-Length": str(len(payload))}),
        payload,
    )
    request.connection.finish()


@asynccontextmanager
async def server_peer(server):
    sockets = bind_sockets(0, HOST, family=socket.AF_INET)
    server.add_sockets(sockets)
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(HOST, sockets[0].getsockname()[1]), BOUND
        )
        try:
            yield reader, writer
        finally:
            writer.close()
            await asyncio.wait_for(writer.wait_closed(), BOUND)
    finally:
        server.stop()
        await asyncio.wait_for(server.close_all_connections(), BOUND)


async def send(writer, data):
    writer.write(data)
    await asyncio.wait_for(writer.drain(), BOUND)


async def expect_response(reader, payload=b"/first"):
    raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), BOUND)
    status, lines = raw.decode("latin1").split("\r\n", 1)
    assert status == "HTTP/1.1 200 OK", raw
    length = int(httputil.HTTPHeaders.parse(lines)["Content-Length"])
    assert length == len(payload), raw
    assert await asyncio.wait_for(reader.readexactly(length), BOUND) == payload


async def eof_within(reader, seconds=0.52):
    try:
        byte = await asyncio.wait_for(reader.read(1), seconds)
    except TimeoutError:
        return False
    assert byte == b"", f"expected silence or EOF, got {byte!r}"
    return True


async def explicit_server_header_option():
    try:
        server = HTTPServer(reply, idle_connection_timeout=2, header_timeout=0.12)
    except TypeError as exc:
        assert "unexpected keyword argument 'header_timeout'" in str(exc), exc
        return "OPTION_REJECTED"
    async with server_peer(server) as (reader, writer):
        await send(writer, START)
        assert await eof_within(reader)
        return "EOF_BEFORE_LONG_LIMIT"


async def headers_across_idle_limit(reuse):
    async with server_peer(HTTPServer(reply, idle_connection_timeout=0.50)) as (reader, writer):
        if reuse:
            await send(writer, START + END)
            await expect_response(reader)
        await asyncio.sleep(0.24)
        await send(writer, START)
        if await eof_within(reader, 0.45):
            return "EOF_BEFORE_HEADER_END"
        await send(writer, END)
        await expect_response(reader)
        return "RESPONSE_SERVED"


async def silent_server_connection(reuse):
    async with server_peer(HTTPServer(reply, idle_connection_timeout=0.14)) as (reader, writer):
        if reuse:
            await send(writer, START + END)
            await expect_response(reader)
        assert await eof_within(reader)
        return "EOF_WHILE_SILENT"


async def pipeline():
    async with server_peer(HTTPServer(reply)) as (reader, writer):
        await send(writer, START + END + (
            b"\r\nGET /second HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        ))
        await expect_response(reader)
        await expect_response(reader, b"/second")
        assert await eof_within(reader)
        return "TWO_RESPONSES_THEN_EOF"


async def post(stall):
    options = dict(idle_connection_timeout=2, body_timeout=0.14) if stall else dict(
        idle_connection_timeout=0.14, body_timeout=1
    )
    async with server_peer(HTTPServer(reply, **options)) as (reader, writer):
        await send(writer, POST)
        assert await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), BOUND) == (
            b"HTTP/1.1 100 (Continue)\r\n\r\n"
        )
        if stall:
            assert await eof_within(reader)
            return "EOF_DURING_BODY"
        await asyncio.sleep(0.28)
        await send(writer, b"x")
        await expect_response(reader, b"/firstx")
        return "RESPONSE_SERVED"


class ResponseObserver(httputil.HTTPMessageDelegate):
    def __init__(self):
        self.codes = []
        self.finished = False

    def headers_received(self, start_line, headers):
        self.codes.append(start_line.code)

    def finish(self):
        self.finished = True


@asynccontextmanager
async def response_peer(parameters):
    peers = asyncio.Queue()
    listener = await asyncio.start_server(lambda r, w: peers.put_nowait((r, w)), HOST, 0)
    stream = IOStream(socket.socket())
    try:
        await asyncio.wait_for(stream.connect(listener.sockets[0].getsockname()), BOUND)
        reader, writer = await asyncio.wait_for(peers.get(), BOUND)
        try:
            yield HTTP1Connection(stream, is_client=True, params=parameters), reader, writer
        finally:
            writer.close()
            await asyncio.wait_for(writer.wait_closed(), BOUND)
    finally:
        stream.close()
        listener.close()
        await listener.wait_closed()


async def start_request(connection):
    await asyncio.wait_for(connection.write_headers(
        httputil.RequestStartLine("GET", "/", "HTTP/1.1"),
        httputil.HTTPHeaders({"Host": "localhost"}),
    ), BOUND)
    connection.finish()


async def client_observation(split):
    options = dict(idle_connection_timeout=2, header_timeout=0.12) if split else dict(
        header_timeout=0.14
    )
    try:
        parameters = HTTP1ConnectionParameters(**options)
    except TypeError as exc:
        assert split and "unexpected keyword argument 'idle_connection_timeout'" in str(exc), exc
        return "OPTION_REJECTED"
    async with response_peer(parameters) as (connection, reader, writer):
        await start_request(connection)
        request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), BOUND)
        assert request.startswith(b"GET / HTTP/1.1\r\n")
        observer = ResponseObserver()
        read = asyncio.ensure_future(connection.read_response(observer))
        try:
            if split:
                await asyncio.sleep(0.25)
                assert not read.done(), "header timeout ran before the first byte"
                await send(writer, b"HTTP/1.1 204 No Content\r\n\r\n")
                assert await asyncio.wait_for(read, BOUND) is True
                assert observer.codes == [204] and observer.finished
                return "RESPONSE_SERVED"
            assert await asyncio.wait_for(read, BOUND) is False
            assert not observer.codes and not observer.finished
            assert await eof_within(reader)
            return "EOF_WHILE_SILENT"
        finally:
            if not read.done():
                read.cancel()
                await asyncio.gather(read, return_exceptions=True)


async def main():
    assert Path(tornado.__file__).resolve().parent == Path.cwd() / "tornado"
    outcomes = {
        "server_explicit_header_option": await explicit_server_header_option(),
        "connection_explicit_idle_option": await client_observation(split=True),
        "first_headers_straddle_idle_limit": await headers_across_idle_limit(reuse=False),
        "next_headers_straddle_idle_limit": await headers_across_idle_limit(reuse=True),
        "silent_initial_connection": await silent_server_connection(reuse=False),
        "silent_reused_connection": await silent_server_connection(reuse=True),
        "pipelined_then_close": await pipeline(),
        "delayed_body": await post(stall=False),
        "stalled_body": await post(stall=True),
        "client_header_only_silent_peer": await client_observation(split=False),
    }
    print(json.dumps(outcomes))


if __name__ == "__main__":
    asyncio.run(main())
