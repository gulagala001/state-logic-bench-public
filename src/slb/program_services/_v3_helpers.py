"""Shared black-box HTTP, concurrency, SIGKILL/SIGSTOP, and external-stub helpers for v3 Track C verifiers."""

from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit

from slb.v2.track_c_program import CandidateProgramError, CandidateStartupError, ProgramServiceContext


@dataclass(frozen=True)
class ClockSample:
    """An in-process TTL may use monotonic time, a durable deadline usually uses Unix time."""

    monotonic: float
    unix: float

    @classmethod
    def now(cls) -> ClockSample:
        return cls(time.monotonic(), time.time())

    def elapsed(self) -> tuple[float, float]:
        return time.monotonic() - self.monotonic, time.time() - self.unix

    def wait_elapsed(self, seconds: float) -> None:
        # A VM can adjust its wall clock backwards during a sleep. Never send
        # an after-expiry request until both possible clocks have crossed it.
        while True:
            mono, wall = self.elapsed()
            left = seconds - min(mono, wall)
            if left <= 0:
                return
            if mono + left > seconds + 1:
                raise RuntimeError("wall clock jumped during the deadline probe")
            time.sleep(left)

    def require_open(self, ttl: float) -> None:
        # A missed probe window is an infrastructure error, not evidence
        # that a receipt expired early or that a replay extended its TTL.
        if max(self.elapsed()) >= ttl:
            raise RuntimeError("missed the before-expiry probe window")


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def http_json(
    base_url: str,
    method: str,
    path: str,
    *,
    body: Any = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 8.0,
) -> tuple[int, Any]:
    parts = urlsplit(base_url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    req_headers = {"Accept": "application/json"}
    payload: bytes | None = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method.upper(), path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if raw.strip():
            try:
                parsed: Any = json.loads(raw)
            except json.JSONDecodeError:
                parsed = raw
        else:
            parsed = None
        return resp.status, parsed
    finally:
        conn.close()


def wait_http_ready(
    ctx: ProgramServiceContext,
    base_url: str,
    proc: subprocess.Popen[Any],
    *,
    path: str = "/health",
    timeout: float = 12.0,
) -> None:
    deadline = min(ctx.deadline, time.monotonic() + timeout)
    last_err = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stderr = ""
            if proc.stderr is not None:
                try:
                    stderr = proc.stderr.read()[-1500:]
                except Exception:
                    pass
            raise CandidateStartupError(f"Service exited early (rc={proc.returncode}): {stderr}")
        try:
            status, _ = http_json(base_url, "GET", path, timeout=min(1.0, max(0.2, deadline - time.monotonic())))
            if 200 <= status < 300:
                return
            last_err = f"status={status}"
        except OSError as exc:
            last_err = str(exc)
        time.sleep(0.05)
    ctx.remaining()  # A shorter overall budget is not a failed health probe.
    raise CandidateStartupError(f"Service did not become ready at {base_url}{path}: {last_err}")


def poll_until(
    ctx: ProgramServiceContext,
    predicate: Callable[[], Any],
    *,
    timeout: float = 6.0,
    interval: float = 0.05,
    description: str = "condition",
) -> Any:
    deadline = min(ctx.deadline, time.monotonic() + timeout)
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise CandidateProgramError(f"Timed out waiting for {description} after {timeout:.2f}s")


def barrier_wave(
    ctx: ProgramServiceContext,
    actions: Sequence[Callable[[], Any]],
    *,
    workers: int | None = None,
) -> list[Any]:
    count = len(actions)
    if count == 0:
        return []
    width = min(count, workers or count)
    barrier = threading.Barrier(width)

    def _run(fn: Callable[[], Any]) -> Any:
        barrier.wait(timeout=min(10.0, ctx.remaining()))
        return fn()

    with ThreadPoolExecutor(max_workers=width) as pool:
        futures = [pool.submit(_run, fn) for fn in actions]
        return [f.result(timeout=ctx.remaining()) for f in futures]


def _wait_process_stopped(pid: int, timeout: float = 2.0) -> bool:
    """Confirm the target process has actually entered OS stopped state (T) before fault callbacks run."""
    deadline = time.monotonic() + timeout
    proc_stat = Path(f"/proc/{pid}/stat")
    while time.monotonic() < deadline:
        if proc_stat.is_file():
            try:
                raw = proc_stat.read_text(encoding="utf-8", errors="replace")
                rparen = raw.rfind(")")
                if rparen != -1:
                    state = raw[rparen + 2 : rparen + 3]
                    if state in ("T", "t"):
                        return True
            except OSError:
                return False
        else:
            res = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
            if res.returncode != 0:
                return False
            if "T" in res.stdout.strip():
                return True
        time.sleep(0.01)
    return False


def with_sigstop_pause(proc: subprocess.Popen[Any], body: Callable[[], Any]) -> Any:
    """Pause a candidate process group with SIGSTOP, confirm stopped state, run `body()`, and always resume with SIGCONT."""
    if proc.poll() is not None:
        raise CandidateProgramError(f"Cannot SIGSTOP exited candidate (rc={proc.returncode})")
    os.killpg(proc.pid, signal.SIGSTOP)
    try:
        if not _wait_process_stopped(proc.pid):
            raise CandidateProgramError(f"Candidate PID {proc.pid} did not enter stopped state after SIGSTOP")
        return body()
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGCONT)
            except ProcessLookupError:
                pass


_MAX_STUB_BODY_BYTES = 4 * 1024 * 1024


def _read_http_body(handler: BaseHTTPRequestHandler) -> bytes:
    te = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in te:
        chunks = bytearray()
        while True:
            line = handler.rfile.readline(4096)
            if not line:
                break
            size_hex = line.split(b";", 1)[0].strip()
            if not size_hex:
                continue
            size = int(size_hex, 16)
            if size == 0:
                # Consume optional trailer headers up to blank line.
                while True:
                    trailer = handler.rfile.readline(4096)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            if len(chunks) + size > _MAX_STUB_BODY_BYTES:
                raise ValueError("Chunked request body exceeds stub size cap")
            data = handler.rfile.read(size)
            chunks.extend(data)
            # Consume trailing CRLF after chunk data.
            handler.rfile.readline(4)
        return bytes(chunks)
    length = int(handler.headers.get("Content-Length", "0") or "0")
    if length < 0 or length > _MAX_STUB_BODY_BYTES:
        raise ValueError(f"Invalid Content-Length: {length}")
    return handler.rfile.read(length) if length > 0 else b""


class ExternalLedgerStub:
    """Irreversible external side-effect stub server with fault injection and commit ledger."""

    def __init__(self, handler_fn: Callable[[str, str, dict[str, Any] | None, "ExternalLedgerStub"], tuple[int, Any]]) -> None:
        self._handler_fn = handler_fn
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.records: list[dict[str, Any]] = []
        self.state: dict[str, Any] = {}
        self.fault: dict[str, Any] = {"mode": "ok"}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def set_fault(self, mode: str, **kwargs: Any) -> None:
        with self.condition:
            self.fault = {"mode": mode, **kwargs}
            self.condition.notify_all()

    def clear_fault(self) -> None:
        self.set_fault("ok")

    def record(self, entry: dict[str, Any]) -> None:
        with self.condition:
            self.records.append(dict(entry))
            self.condition.notify_all()

    def wait_records(self, predicate: Callable[[list[dict[str, Any]]], bool], timeout: float = 6.0) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        with self.condition:
            while not predicate(self.records):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise CandidateProgramError(
                        f"Timed out waiting for external stub ledger state; saw {len(self.records)} records"
                    )
                self.condition.wait(timeout=rem)
            return list(self.records)

    def __enter__(self) -> ExternalLedgerStub:
        stub = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _dispatch(self) -> None:
                raw = _read_http_body(self)
                payload: dict[str, Any] | None = None
                if raw:
                    try:
                        decoded = json.loads(raw.decode("utf-8"))
                        if isinstance(decoded, dict):
                            payload = decoded
                    except json.JSONDecodeError:
                        payload = None
                try:
                    status, resp_body = stub._handler_fn(self.command, self.path, payload, stub)
                except ConnectionAbortedError:
                    # Simulate hard socket drop after external commit (lost reply).
                    self.close_connection = True
                    return
                body_bytes = b"" if resp_body is None else json.dumps(resp_body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body_bytes)))
                self.send_header("Connection", "close")
                self.end_headers()
                if body_bytes:
                    self.wfile.write(body_bytes)

            def do_GET(self) -> None:
                self._dispatch()

            def do_POST(self) -> None:
                self._dispatch()

            def do_PUT(self) -> None:
                self._dispatch()

            def do_DELETE(self) -> None:
                self._dispatch()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
