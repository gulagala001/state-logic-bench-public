"""Byte relay for HTTP over an attached Docker CLI, not a verifier.

All TCP sockets are loopback-only. Inside Docker there is one fixed destination
(the candidate); on the host there is one fixed destination (the active test
fixture). The frames carry no destination, command, or fault injection data.
"""

from __future__ import annotations

import ctypes
import os
import socket
import struct
import subprocess
import sys
import threading
from contextlib import suppress
from pathlib import Path

_FRAME = struct.Struct("!BII")
_OPEN, _DATA, _CLOSE = range(3)
_CHUNK = 32 * 1024
_MAX_STREAMS = 96
_CANDIDATE_PORT = 18080
_READY = b"SLB HTTP relay ready\n"
RUNTIME_SUFFIXES = frozenset({".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".go", ".rs"})


def _close(sock):
    # Also interrupt any cross-thread recv/send before discarding its descriptor.
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    sock.close()


class LoopbackRelay:
    def __init__(self, reader, writer, *, host, target_port):
        self.reader = reader
        self.writer = writer
        self.target_port = target_port
        self._next = 1 if host else 2
        self._parity = self._next % 2
        self._send_lock = threading.Lock()
        self._lock = threading.Lock()
        self._streams = {}
        self._closed = False

    def _send(self, kind, stream, data=b""):
        with self._send_lock:
            self.writer.write(_FRAME.pack(kind, stream, len(data)) + data)
            self.writer.flush()

    def _discard(self, stream):
        with self._lock:
            sock = self._streams.pop(stream, None)
        if sock is not None:
            _close(sock)
        return sock is not None

    def close(self):
        with self._lock:
            self._closed = True
            streams, self._streams = self._streams, {}
        for sock in streams.values():
            _close(sock)

    def _add(self, stream, sock):
        with self._lock:
            if self._closed or len(self._streams) >= _MAX_STREAMS or stream in self._streams:
                return False
            self._streams[stream] = sock
            return True

    def _pump(self, stream, sock):
        try:
            while data := sock.recv(_CHUNK):
                self._send(_DATA, stream, data)
        except OSError:
            pass
        finally:
            if self._discard(stream):
                with suppress(OSError):
                    self._send(_CLOSE, stream)

    def open(self, sock):
        """Take ownership of one local client socket and open a stream."""
        with self._lock:
            stream = self._next
            self._next += 2
        if not self._add(stream, sock):
            _close(sock)
            return
        try:
            self._send(_OPEN, stream)
            self._start_pump(stream, sock)
        except (OSError, RuntimeError):
            self._discard(stream)
            raise

    def _start_pump(self, stream, sock):
        threading.Thread(target=self._pump, args=(stream, sock), daemon=True).start()

    def run(self):
        try:
            while header := self.reader.read(_FRAME.size):
                kind, stream, size = _FRAME.unpack(header)
                if (not stream or kind not in {_OPEN, _DATA, _CLOSE}
                        or (kind == _DATA and not 0 < size <= _CHUNK)
                        or (kind != _DATA and size != 0)):
                    return
                if kind == _OPEN:
                    if stream % 2 == self._parity:
                        return
                    try:
                        sock = socket.create_connection(("127.0.0.1", self.target_port), timeout=0.25)
                    except OSError:
                        self._send(_CLOSE, stream)
                        continue
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    sock.settimeout(4)
                    if not self._add(stream, sock):
                        _close(sock)
                        self._send(_CLOSE, stream)
                    else:
                        try:
                            self._start_pump(stream, sock)
                        except RuntimeError:
                            self._discard(stream)
                            self._send(_CLOSE, stream)
                elif kind == _CLOSE:
                    self._discard(stream)
                else:
                    data = self.reader.read(size)
                    if len(data) != size:
                        return
                    with self._lock:
                        sock = self._streams.get(stream)
                    if sock is not None:
                        try:
                            sock.sendall(data)
                        except OSError:
                            self._discard(stream)
                            self._send(_CLOSE, stream)
        except (OSError, struct.error):
            pass
        finally:
            self.close()


def protect_stdio():
    # The relay and candidate share a non-root UID. Prevent procfs access to
    # the relay's attached descriptors across that boundary (PR_SET_DUMPABLE).
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "could not protect relay descriptors")


def container_main():
    protect_stdio()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(_MAX_STREAMS)
    port = listener.getsockname()[1]
    relay = LoopbackRelay(sys.stdin.buffer, sys.stdout.buffer, host=False, target_port=_CANDIDATE_PORT)

    def listen():
        while True:
            conn, _ = listener.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(4)
            try:
                relay.open(conn)
            except (OSError, RuntimeError):
                return

    def receive():
        relay.run()
        os._exit(1)  # EOF from the Docker client ends the whole container.

    source = f"/candidate/{sys.argv[1]}"
    suffix = Path(source).suffix
    env = {
        "PATH": os.environ.get("PATH", os.defpath), "HOME": "/tmp", "TMPDIR": "/tmp",
        "GOCACHE": "/tmp/go-cache", "GOTOOLCHAIN": "local", "GOPROXY": "off", "GOSUMDB": "off",
        "CGO_ENABLED": "0", "CARGO_NET_OFFLINE": "true",
    }
    io = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
              env=env, cwd="/state")
    sys.stdout.buffer.write(_READY)
    sys.stdout.buffer.flush()
    threading.Thread(target=listen, daemon=True).start()
    threading.Thread(target=receive, daemon=True).start()
    if suffix == ".py":
        command = [sys.executable, "-B", source]
    elif suffix in {".go", ".rs"}:
        build = (["go", "build", "-o", "/tmp/service", source] if suffix == ".go"
                 else ["rustc", "--edition=2021", "-o", "/tmp/service", source])
        if subprocess.run(build, **io).returncode != 0:
            os._exit(70)
        command = ["/tmp/service"]
    else:
        command = ["node", source]
    # PID 1 is protected against signals from the same PID namespace; it
    # remains able to reap reparented candidate children.
    try:
        candidate = subprocess.Popen(
            [*command, "--host", "127.0.0.1", "--port", str(_CANDIDATE_PORT),
             "--db", "/state/service.sqlite3", "--downstream-url", f"http://127.0.0.1:{port}"], **io,
        )
    except OSError:
        os._exit(70)
    while True:
        pid, status = os.wait()
        if pid == candidate.pid:
            break
    # Reserve Docker CLI codes 125–127 and 137 for launch errors / real kills.
    os._exit(0 if status == 0 else 70)


if __name__ == "__main__":
    container_main()
