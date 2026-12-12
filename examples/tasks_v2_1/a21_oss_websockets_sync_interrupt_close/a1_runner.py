#!/usr/bin/env python3
"""Offline probes. Run from the pinned checkout with PYTHONPATH=src."""

import json
import select
import socket
import threading
from concurrent.futures import Future, wait
from contextlib import ExitStack, contextmanager
from http import HTTPStatus
from pathlib import Path

from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK, InvalidStatus
from websockets.frames import CLOSE, PING, TEXT, Close, Frame
from websockets.protocol import CLOSED
from websockets.server import ServerProtocol
from websockets.sync.client import connect


IO_LIMIT = 5
SHUTDOWN_LIMIT = 2
CLOSE_TIMEOUT = 0.2


class MissedReadWakeup(socket.socket):
    """Transport double for a platform that doesn't wake an in-flight read.

    Keep a reference to the real socket for the read. Local teardown closes
    the public descriptor and stops writes, but the pending read still waits
    for data or EOF from the peer. Model that ordering explicitly instead of
    trying to win the OS race in CPython #154224. No library hooks are patched.
    """

    def __init__(self, sock):
        self.reader = sock.dup()
        super().__init__(sock.family, sock.type, sock.proto, fileno=sock.detach())
        self.fail_writes = False

    def recv(self, size):
        if self.gettimeout() == 0:
            return super().recv(size)
        # Socket timeouts for writes mustn't change the simulated missed wakeup.
        # Cleanup sends peer EOF, even if the observed operation was stuck.
        readable, _, _ = select.select([self.reader], [], [], 2 * IO_LIMIT)
        assert readable, "test transport wasn't released by its peer"
        return self.reader.recv(size)

    def sendall(self, data):
        if self.fail_writes:
            raise BrokenPipeError("transport lost its write side")
        super().sendall(data)

    def shutdown(self, how):
        super().shutdown(socket.SHUT_WR if how == socket.SHUT_RDWR else how)


class Peer:
    """Drive the wire independently of the synchronous connection under test."""

    def __init__(self, sock):
        self.sock = sock
        self.protocol = ServerProtocol()
        self.pending = []

    def event(self):
        while not self.pending:
            data = self.sock.recv(4096)
            assert data, "unexpected EOF from client"
            self.protocol.receive_data(data)
            self.pending.extend(self.protocol.events_received())
        return self.pending.pop(0)

    def flush(self, *, withhold_eof=False):
        for data in self.protocol.data_to_send():
            if data:
                self.sock.sendall(data)
            elif not withhold_eof:
                self.sock.shutdown(socket.SHUT_WR)

    def accept(self):
        self.protocol.send_response(self.protocol.accept(self.event()))
        self.flush()

    def reject(self):
        self.event()  # read the full request before responding
        self.sock.sendall(
            b"HTTP/1.1 410 Gone\r\nConnection: keep-alive\r\nContent-Length: 0\r\n\r\n"
        )

    def frame(self, opcode, payload):
        event = self.event()
        assert isinstance(event, Frame) and event.opcode is opcode and event.data == payload, event


class Wire:
    def __init__(self, client, peer, *, close_timeout):
        self.client = client
        self.peer = peer
        self.calls = []
        self.close_timeout = close_timeout

    def start(self, operation, *args, **kwargs):
        # Keep the exception as a result, distinct from a watchdog expiry.
        started = threading.Event()
        result = Future()

        def run():
            started.set()
            try:
                value = operation(*args, **kwargs)
            except Exception as exc:
                value = exc
            result.set_result(value)

        thread = threading.Thread(target=run, daemon=True)
        self.calls.append(thread)
        thread.start()
        assert started.wait(IO_LIMIT), "test worker didn't start"
        return result

    def start_open(self, *, open_timeout=IO_LIMIT):
        return self.start(
            connect,
            "ws://127.0.0.1/",
            sock=self.client,
            proxy=None,
            compression=None,
            ping_interval=None,
            open_timeout=open_timeout,
            close_timeout=self.close_timeout,
            legacy=True,
        )

    def open(self):
        opening = self.start_open()
        self.peer.accept()
        assert wait([opening], timeout=IO_LIMIT).done, "valid handshake didn't finish"
        ws = opening.result()
        if isinstance(ws, Exception):
            raise ws
        return ws


@contextmanager
def wire(*, missed_wakeup=False):
    left, right = socket.socketpair()
    with ExitStack() as stack:
        stack.enter_context(left)
        stack.enter_context(right)
        if missed_wakeup:
            client = stack.enter_context(MissedReadWakeup(left))
            stack.callback(client.reader.close)
        else:
            client = left
        right.settimeout(IO_LIMIT)
        exchange = Wire(
            client, Peer(right), close_timeout=CLOSE_TIMEOUT if missed_wakeup else IO_LIMIT
        )
        try:
            yield exchange
        finally:
            # Release actual reads before joining, including on assertion failure.
            right.close()
            for thread in exchange.calls:
                thread.join(IO_LIMIT)
                assert not thread.is_alive(), "worker didn't exit even after peer EOF"


def opening_timeout():
    with wire(missed_wakeup=True) as link:
        result = link.start_open(open_timeout=CLOSE_TIMEOUT)
        link.peer.event()  # the peer has the request but sends no response or EOF
        if not wait([result], timeout=SHUTDOWN_LIMIT).done:
            return "STALLED_UNTIL_PEER_EOF"
        assert isinstance(result.result(), TimeoutError), result.result()
        return "OPEN_TIMEOUT_REPORTED"


def silent_peer_close():
    with wire(missed_wakeup=True) as link:
        ws = link.open()
        read = link.start(ws.recv)
        assert not read.done(), "an idle receive completed before shutdown"
        closing = link.start(ws.close, 1000, "stop")
        link.peer.frame(CLOSE, Close(1000, "stop").serialize())
        # No close reply and no transport EOF while observing either caller.
        if wait([closing, read], timeout=SHUTDOWN_LIMIT).not_done:
            return "STALLED_UNTIL_PEER_EOF"
        assert closing.result() is None, closing.result()
        assert isinstance(read.result(), ConnectionClosedError), read.result()
        assert ws.state is CLOSED
        return "CLOSE_RETURNED_AND_RECEIVE_ENDED"


def peer_close_without_eof():
    with wire(missed_wakeup=True) as link:
        ws = link.open()
        link.peer.protocol.send_close(1000, "peer finished")
        link.peer.flush()
        link.peer.frame(CLOSE, Close(1000, "peer finished").serialize())
        link.peer.flush(withhold_eof=True)
        closing = link.start(ws.close)
        if not wait([closing], timeout=SHUTDOWN_LIMIT).done:
            return "STALLED_UNTIL_PEER_EOF"
        assert closing.result() is None, closing.result()
        try:
            ws.recv(timeout=IO_LIMIT)
        except ConnectionClosedOK as exc:
            assert exc.rcvd == exc.sent == Close(1000, "peer finished")
            return "CLEAN_CLOSE_REPORTED"
        raise AssertionError("receive should report a completed closing handshake")


def write_failure():
    with wire(missed_wakeup=True) as link:
        ws = link.open()
        link.client.fail_writes = True
        sending = link.start(ws.send, "cannot be written")
        if not wait([sending], timeout=SHUTDOWN_LIMIT).done:
            return "STALLED_UNTIL_PEER_EOF"
        exc = sending.result()
        assert isinstance(exc, ConnectionClosedError), exc
        assert isinstance(exc.__cause__, BrokenPipeError), exc.__cause__
        assert ws.state is CLOSED
        return "WRITE_FAILURE_REPORTED"


def text_round_trip():
    with wire() as link:
        ws = link.open()
        message = "hello \N{SNOWMAN}"
        ws.send(message)
        link.peer.frame(TEXT, message.encode())
        link.peer.protocol.send_text(message.encode())
        link.peer.flush()
        assert ws.recv(timeout=IO_LIMIT) == message
        return "TEXT_DELIVERED"


def unexpected_peer_eof():
    with wire() as link:
        ws = link.open()
        link.peer.sock.shutdown(socket.SHUT_WR)
        try:
            ws.recv(timeout=IO_LIMIT)
        except ConnectionClosedError as exc:
            assert exc.rcvd is None and exc.sent is None
            assert ws.state is CLOSED
            return "ABNORMAL_CLOSE_REPORTED"
        raise AssertionError("receive should report a transport loss")


def ping_pong():
    with wire() as link:
        ws = link.open()
        pong = ws.ping(b"probe")
        link.peer.frame(PING, b"probe")
        assert not pong.is_set()
        link.peer.flush()  # let the peer's protocol send its pong
        assert pong.wait(IO_LIMIT), "pong was not acknowledged"
        return "PONG_ACKNOWLEDGED"


def clean_close():
    with wire() as link:
        ws = link.open()
        closing = link.start(ws.close, 1000, "done")
        link.peer.frame(CLOSE, Close(1000, "done").serialize())
        link.peer.flush()
        assert wait([closing], timeout=IO_LIMIT).done
        assert closing.result() is None, closing.result()
        assert ws.state is CLOSED
        try:
            ws.recv(timeout=IO_LIMIT)
        except ConnectionClosedOK as exc:
            assert exc.rcvd == exc.sent == Close(1000, "done")
            return "CLEAN_CLOSE_REPORTED"
        raise AssertionError("receive should report a completed closing handshake")


def receive_timeout_then_message():
    with wire() as link:
        ws = link.open()
        try:
            ws.recv(timeout=0)
        except TimeoutError:
            pass
        else:
            raise AssertionError("empty receive should time out")
        link.peer.protocol.send_text(b"still open")
        link.peer.flush()
        assert ws.recv(timeout=IO_LIMIT) == "still open"
        return "RECEIVE_TIMED_OUT_THEN_RECOVERED"


def rejected_upgrade():
    with wire() as link:
        result = link.start_open()
        link.peer.reject()
        assert wait([result], timeout=IO_LIMIT).done, "HTTP rejection didn't surface"
        exc = result.result()
        assert isinstance(exc, InvalidStatus) and exc.response.status_code == HTTPStatus.GONE, exc
        return "HTTP_REJECTION_REPORTED"


def main():
    # Fail loudly if the runner was pointed at a globally installed package.
    import websockets

    assert Path(websockets.__file__).resolve().is_relative_to(Path.cwd() / "src")
    scenarios = (
        opening_timeout, silent_peer_close, peer_close_without_eof, write_failure,
        text_round_trip, unexpected_peer_eof, ping_pong, clean_close,
        receive_timeout_then_message, rejected_upgrade,
    )
    print(json.dumps({scenario.__name__: scenario() for scenario in scenarios}))


if __name__ == "__main__":
    main()
