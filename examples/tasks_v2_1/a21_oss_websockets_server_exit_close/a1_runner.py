"""Execute the shutdown scenarios on the checkout supplied via PYTHONPATH."""
from __future__ import annotations

import asyncio
import json
import socket
import threading
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from pathlib import Path

import websockets
from websockets.asyncio.client import connect as async_connect
from websockets.asyncio.server import serve as async_serve
from websockets.exceptions import ConnectionClosedOK, InvalidStatus
from websockets.sync.client import connect as sync_connect
from websockets.sync.server import serve as sync_serve

GUARD = 3
PROBE = 0.3
OPTIONS = {"open_timeout": GUARD, "close_timeout": 0.2, "ping_interval": None}


def background(callback):
    result = Future()

    def run():
        try:
            result.set_result(callback())
        except BaseException as exc:
            result.set_exception(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, result


def finish(worker):
    thread, result = worker
    thread.join(GUARD)
    assert not thread.is_alive(), "worker did not finish"
    return result.result()


@contextmanager
def threaded_server(handler, **kwargs):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        uri = f"ws://127.0.0.1:{listener.getsockname()[1]}"
        server = sync_serve(handler, sock=listener, **OPTIONS, **kwargs)
        accepting = background(server.serve_forever)
        try:
            yield server, uri, accepting
        finally:
            if server.fileno() != -1:
                finish(background(server.shutdown))
            finish(accepting)


def sync_client(uri):
    return sync_connect(uri, proxy=None, **OPTIONS)


def close_codes(exc):
    return exc.rcvd.code if exc.rcvd else None, exc.sent.code if exc.sent else None


def sync_stop_open(*, context_exit=False):
    count = 2 if context_exit else 1
    observations = [Future() for _ in range(count)]

    def handler(ws):
        index = int(ws.recv(GUARD))
        ws.send("ready")
        try:
            ws.recv(GUARD)
        except ConnectionClosedOK as exc:
            observations[index].set_result(close_codes(exc))

    with threaded_server(handler) as (server, uri, accepting):
        with ExitStack() as stack:
            clients = [stack.enter_context(sync_client(uri)) for _ in range(count)]
            for index, client in enumerate(clients):
                client.send(str(index))
                assert client.recv(GUARD) == "ready"

            def exit_context():
                with server:
                    pass

            stopping = background(exit_context if context_exit else server.shutdown)
            try:
                finish(accepting)
                outcomes = []
                for client in clients:
                    try:
                        client.recv(PROBE)
                    except TimeoutError:
                        outcomes.append("OPEN_AFTER_STOP")
                    except ConnectionClosedOK as exc:
                        assert close_codes(exc) == (1001, 1001)
                        outcomes.append("GOING_AWAY_HANDSHAKE")
                    else:
                        raise AssertionError("unexpected message during shutdown")
                assert len(set(outcomes)) == 1
                outcome = outcomes[0]
            finally:
                # On the base tree, closing the client is what unblocks the handler.
                for client in clients:
                    client.close()
                finish(stopping)
            expected = (1001, 1001) if outcome == "GOING_AWAY_HANDSHAKE" else (1000, 1000)
            assert [result.result(GUARD) for result in observations] == [expected] * count
            return outcome


def sync_pending_upgrade():
    requested = threading.Event()
    release = threading.Event()

    def process_request(ws, request):
        requested.set()
        assert release.wait(GUARD)

    def handler(ws):
        # An accepted upgrade is tested by the client; no need to keep it open.
        pass

    def attempt_upgrade(uri):
        try:
            with sync_client(uri):
                return "UPGRADE_ACCEPTED"
        except InvalidStatus as exc:
            assert exc.response.status_code == 503
            return "UPGRADE_REJECTED_503"

    with threaded_server(handler, process_request=process_request) as (server, uri, accepting):
        opening = background(lambda: attempt_upgrade(uri))
        stopping = None
        try:
            assert requested.wait(GUARD)
            stopping = background(server.shutdown)
            finish(accepting)
        finally:
            release.set()
            try:
                outcome = finish(opening)
            finally:
                if stopping is not None:
                    finish(stopping)
        return outcome


def sync_wait_for_handler():
    cleaning = threading.Event()
    release = threading.Event()
    returned = threading.Event()

    def handler(ws):
        try:
            ws.close()
            cleaning.set()
            assert release.wait(GUARD)
        finally:
            returned.set()

    with threaded_server(handler) as (server, uri, accepting):
        stopping = None
        try:
            with sync_client(uri) as client:
                try:
                    client.recv(GUARD)
                except ConnectionClosedOK as exc:
                    assert close_codes(exc) == (1000, 1000)
                else:
                    raise AssertionError("expected handler to close the wire")
                assert cleaning.wait(GUARD)
                stopping = background(server.shutdown)
                finish(accepting)
                stopping[0].join(PROBE)
                early_return = not stopping[0].is_alive()
                assert not returned.is_set()
        finally:
            release.set()
            if stopping is not None:
                finish(stopping)
        assert returned.wait(GUARD)
    return "RETURNED_WITH_HANDLER_RUNNING" if early_return else "WAITED_FOR_HANDLER"


def sync_empty_stop():
    with threaded_server(lambda ws: None) as (server, uri, accepting):
        finish(background(server.shutdown))
        finish(accepting)
        finish(background(server.shutdown))
        try:
            with socket.create_connection(("127.0.0.1", int(uri.rsplit(":", 1)[1])), timeout=GUARD):
                raise AssertionError("listener still accepts TCP connections")
        except ConnectionRefusedError:
            return "LISTENER_STOPPED"


def sync_peer_close():
    observed = Future()

    def handler(ws):
        try:
            ws.recv(GUARD)
        except ConnectionClosedOK as exc:
            observed.set_result(close_codes(exc))

    with threaded_server(handler) as (server, uri, _):
        with sync_client(uri) as client:
            client.close()
            assert (client.close_code, observed.result(GUARD), server.fileno() != -1) == (
                1000, (1000, 1000), True,
            )
    return "PEER_CLOSE_HANDSHAKE"


def async_client(server):
    port = server.sockets[0].getsockname()[1]
    return async_connect(f"ws://127.0.0.1:{port}", proxy=None, **OPTIONS)


async def listener_stopped(server):
    while server.is_serving():
        await asyncio.sleep(0)


async def async_stop_open():
    observed = asyncio.get_running_loop().create_future()

    async def handler(ws):
        await ws.send("ready")
        try:
            await ws.recv()
        except ConnectionClosedOK as exc:
            observed.set_result(close_codes(exc))

    async with async_serve(handler, "127.0.0.1", 0, **OPTIONS) as server:
        async with async_client(server) as client:
            assert await client.recv() == "ready"
            server.close()
            try:
                await client.recv()
            except ConnectionClosedOK as exc:
                assert close_codes(exc) == (1001, 1001)
            else:
                raise AssertionError("expected a going-away frame")
            await server.wait_closed()
            assert observed.result() == (1001, 1001)
    return "GOING_AWAY_HANDSHAKE"


async def async_pending_upgrade():
    requested = asyncio.Event()
    release = asyncio.Event()

    async def process_request(ws, request):
        requested.set()
        await release.wait()

    async def handler(ws):
        pass

    async with async_serve(handler, "127.0.0.1", 0, process_request=process_request, **OPTIONS) as server:
        async def attempt_upgrade():
            try:
                async with async_client(server):
                    return "UPGRADE_ACCEPTED"
            except InvalidStatus as exc:
                assert exc.response.status_code == 503
                return "UPGRADE_REJECTED_503"

        async with asyncio.TaskGroup() as group:
            opening = group.create_task(attempt_upgrade())
            try:
                await requested.wait()
                server.close()
                await listener_stopped(server)
            finally:
                release.set()
        await server.wait_closed()
        return opening.result()


async def async_wait_for_handler():
    cleaning = asyncio.Event()
    release = asyncio.Event()
    returned = asyncio.Event()

    async def handler(ws):
        await ws.close()
        cleaning.set()
        await release.wait()
        returned.set()

    async with async_serve(handler, "127.0.0.1", 0, **OPTIONS) as server:
        try:
            async with async_client(server) as client:
                await client.wait_closed()
                assert client.close_code == 1000
                await cleaning.wait()
                server.close()
                await listener_stopped(server)
                try:
                    await asyncio.wait_for(server.wait_closed(), PROBE)
                except TimeoutError:
                    outcome = "WAITED_FOR_HANDLER"
                else:
                    outcome = "RETURNED_WITH_HANDLER_RUNNING"
                assert not returned.is_set()
        finally:
            release.set()
        await server.wait_closed()
        assert returned.is_set()
    return outcome


async def async_listener_only():
    async def handler(ws):
        async for message in ws:
            await ws.send(message)

    async with async_serve(handler, "127.0.0.1", 0, **OPTIONS) as server:
        async with async_client(server) as client:
            server.close(close_connections=False)
            await listener_stopped(server)
            await client.send("still here")
            assert await client.recv() == "still here"
            try:
                await asyncio.wait_for(server.wait_closed(), PROBE)
            except TimeoutError:
                pass
            else:
                raise AssertionError("shutdown completed with a live session")
            await client.close()
            assert client.close_code == 1000
        await server.wait_closed()
    return "DRAINED_AFTER_PEER_CLOSE"


async def async_scenarios():
    outcomes = {}
    for scenario in (async_stop_open, async_pending_upgrade, async_wait_for_handler, async_listener_only):
        async with asyncio.timeout(GUARD):
            outcomes[scenario.__name__] = await scenario()
    return outcomes


if __name__ == "__main__":
    assert Path(websockets.__file__).resolve().is_relative_to(Path.cwd() / "src" / "websockets")
    print(json.dumps({
        "sync_stop_open": sync_stop_open(),
        "sync_context_exit_open": sync_stop_open(context_exit=True),
        "sync_pending_upgrade": sync_pending_upgrade(),
        "sync_wait_for_handler": sync_wait_for_handler(),
        "sync_empty_stop": sync_empty_stop(),
        "sync_peer_close": sync_peer_close(),
        **asyncio.run(async_scenarios()),
    }, sort_keys=True))
