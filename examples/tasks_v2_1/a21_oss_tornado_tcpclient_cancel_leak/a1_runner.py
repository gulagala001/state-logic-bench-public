"""Execute the private A1 probes from a Tornado checkout on PYTHONPATH."""

from __future__ import annotations

import asyncio
import errno
import json
import socket
import ssl
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from tornado import test as tornado_test
from tornado.ioloop import IOLoop
from tornado.iostream import IOStream, StreamClosedError
from tornado.tcpclient import TCPClient, _Connector
from tornado.tcpserver import TCPServer

HOST = "127.0.0.1"


class StaticResolver:
    def __init__(self, *addresses):
        self.addresses = addresses

    async def resolve(self, host, port, family):
        return [(socket.AF_INET, address) for address in self.addresses]


class ProbeLoop(asyncio.SelectorEventLoop):
    offset = 0

    def time(self):
        return super().time() + self.offset


@contextmanager
def listener():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setblocking(False)
        sock.bind((HOST, 0))
        sock.listen()
        yield sock


def refused_address():
    # Reserve a real ephemeral address, then close the listener before use.
    with listener() as sock:
        return sock.getsockname()


def client_context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False  # The only peer is this test's loopback listener.
    context.verify_mode = ssl.CERT_NONE
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    return context


class TLSPeer(TCPServer):
    def __init__(self, sock):
        fixtures = Path(tornado_test.__file__).parent
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(fixtures / "test.crt", fixtures / "test.key")
        context.maximum_version = ssl.TLSVersion.TLSv1_2
        super().__init__(ssl_options=context)
        self.accepted = asyncio.get_running_loop().create_future()
        self.add_socket(sock)

    def handle_stream(self, stream, address):
        self.accepted.set_result(stream)

    def stop(self):
        super().stop()
        if self.accepted.done() and not self.accepted.cancelled():
            self.accepted.result().close()


async def cancelled_at_completion(*, tls=False, timeout=None):
    # A1 observes the underlying Future directly. This callback runs before
    # the waiting task (or its timeout wrapper) can consume the result.
    loop = asyncio.get_running_loop()
    owner, method = (IOStream, "start_tls") if tls else (_Connector, "start")
    original = getattr(owner, method)
    completed = []

    def capture(future):
        result = future.result()
        completed.append(result if tls else result[2])
        assert task.cancel()

    def observe(*args, **kwargs):
        future = original(*args, **kwargs)
        future.add_done_callback(capture)
        return future

    with listener() as sock:
        address = sock.getsockname()
        server = TLSPeer(sock) if tls else None
        try:
            with closing(TCPClient(resolver=StaticResolver(address))) as client:
                with patch.object(owner, method, observe):
                    task = asyncio.create_task(client.connect(
                        HOST, address[1], ssl_options=client_context() if tls else None,
                        timeout=timeout,
                    ))
                    await require_cancelled(task)
            stream, = completed
            if server is not None:
                peer = await server.accepted
                await peer.wait_for_handshake()
                if stream.closed():
                    assert await peer.read_until_close() == b""
            else:
                peer, _ = await loop.sock_accept(sock)
                with peer:
                    if stream.closed():
                        assert await loop.sock_recv(peer, 1) == b""
            return "CANCELLED_STREAM_CLOSED" if stream.closed() else "CANCELLED_STREAM_OPEN"
        finally:
            for stream in completed:
                stream.close()
            if server is not None:
                server.stop()


async def require_cancelled(task):
    try:
        await task
    except asyncio.CancelledError:
        assert task.cancelled()
    else:
        raise AssertionError("connection call returned instead of cancelling")


async def cancel_pending_tcp():
    loop = asyncio.get_running_loop()
    start = _Connector.start
    connect = IOStream.connect
    pending = []
    streams = []

    def capture_stream(stream, *args, **kwargs):
        streams.append(stream)
        return connect(stream, *args, **kwargs)

    def observe(*args, **kwargs):
        future = start(*args, **kwargs)
        pending.append(future)
        # Queue cancellation before the loop can deliver socket readiness.
        loop.call_soon(cancel)
        return future

    def cancel():
        assert not pending[0].done()
        assert task.cancel()

    with listener() as sock:
        address = sock.getsockname()
        # No DNS or outbound addresses: use the injected loopback resolver.
        with closing(TCPClient(resolver=StaticResolver(address))) as client:
            with patch.object(_Connector, "start", observe), patch.object(IOStream, "connect", capture_stream):
                task = asyncio.create_task(client.connect(HOST, address[1]))
                await require_cancelled(task)
        future, = pending
        stream, = streams
        assert future.cancelled() and stream.closed()
    return "CANCELLED_STREAM_CLOSED"


async def round_trip(*, tls=False, fallback=False):
    loop = asyncio.get_running_loop()
    with listener() as sock:
        address = sock.getsockname()
        addresses = (refused_address(), address) if fallback else (address,)
        server = TLSPeer(sock) if tls else None
        try:
            with closing(TCPClient(resolver=StaticResolver(*addresses))) as client:
                with closing(await client.connect(
                    HOST, address[1], ssl_options=client_context() if tls else None,
                )) as stream:
                    if server is not None:
                        peer = await server.accepted
                        await stream.write(b"t")
                        assert await peer.read_bytes(1) == b"t"
                        await peer.write(b"s")
                        assert await stream.read_bytes(1) == b"s"
                    else:
                        peer, _ = await loop.sock_accept(sock)
                        with peer:
                            await stream.write(b"t")
                            assert await loop.sock_recv(peer, 1) == b"t"
                            await loop.sock_sendall(peer, b"s")
                            assert await stream.read_bytes(1) == b"s"
        finally:
            if server is not None:
                server.stop()
    return "USABLE_STREAM_RETURNED"


async def connection_refused():
    address = refused_address()
    with closing(TCPClient(resolver=StaticResolver(address))) as client:
        try:
            await client.connect(HOST, address[1])
        except OSError as exc:
            error = exc.real_error if isinstance(exc, StreamClosedError) else exc
            assert isinstance(error, OSError) and error.errno == errno.ECONNREFUSED
        else:
            raise AssertionError("No listener was present")
    return "CONNECTION_REFUSED"


async def tls_deadline():
    loop = asyncio.get_running_loop()
    with listener() as sock:
        address = sock.getsockname()
        with closing(TCPClient(resolver=StaticResolver(address))) as client:
            task = asyncio.create_task(client.connect(
                HOST, address[1], ssl_options=client_context(), timeout=60,
            ))
            async with asyncio.timeout(3):
                peer, _ = await loop.sock_accept(sock)
            with peer:
                async with asyncio.timeout(3):
                    assert await loop.sock_recv(peer, 1) == b"\x16"  # ClientHello
                loop.offset += 61
                try:
                    await task
                except TimeoutError as exc:
                    assert "TLS handshake" in str(exc)
                else:
                    raise AssertionError("The peer did not complete the TLS handshake")
                while await loop.sock_recv(peer, 4096):
                    pass  # Drain unread ClientHello bytes, then observe EOF.
    return "TLS_TIMEOUT_STREAM_CLOSED"


def run(probe, **kwargs):
    loop = ProbeLoop()
    io_loop = IOLoop(make_current=False, asyncio_loop=loop)

    async def bounded():
        async with asyncio.timeout(66 if probe is tls_deadline else 4):
            return await probe(**kwargs)

    try:
        return loop.run_until_complete(bounded())
    finally:
        io_loop.close(all_fds=True)


if __name__ == "__main__":
    print(json.dumps({
        "tcp_cancel_at_completion": run(cancelled_at_completion),
        "tcp_cancel_at_completion_with_deadline": run(cancelled_at_completion, timeout=60),
        "tls_cancel_at_completion": run(cancelled_at_completion, tls=True),
        "tls_cancel_at_completion_with_deadline": run(cancelled_at_completion, tls=True, timeout=60),
        "tcp_cancel_before_completion": run(cancel_pending_tcp),
        "tcp_round_trip": run(round_trip),
        "tls_round_trip": run(round_trip, tls=True),
        "tcp_refused": run(connection_refused),
        "tcp_fallback": run(round_trip, fallback=True),
        "tls_handshake_deadline": run(tls_deadline),
    }))
