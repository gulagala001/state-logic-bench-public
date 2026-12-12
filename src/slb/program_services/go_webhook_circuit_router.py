"""Black-box tests of the Go webhook router against a cooperating local receiver.

The receiver ledger counts committed effects. Its separate transport audit counts
physical POSTs, including attempts that expire, disconnect, or replay an effect.
All synchronization is at HTTP and OS process boundaries, not in candidate state.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import select
import signal
import socket
import subprocess
import threading
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, urlsplit

from slb.program_services import register_program_service
from slb.v2.track_c_program import CandidateProgramError

if TYPE_CHECKING:
    from slb.v2.track_c_program import ProgramServiceContext


_MODES = {"active", "paused", "disabled"}
_CIRCUITS = {"closed", "open", "half_open"}
_STATUSES = {"queued", "delivering", "delivered", "canceled", "dead"}
_POLL = 0.025
_PARALLEL = 12


def _valid_part(value: str) -> bool:
    return (bool(value.strip()) and value not in {".", ".."}
            and not any(c in "/\\" or ord(c) < 32 or 127 <= ord(c) <= 159 or c == "\ufffd" for c in value))


def _part(value: str) -> str:
    if not _valid_part(value):
        raise ValueError(f"invalid fixture path segment: {value!r}")
    return quote(value, safe="")


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class Event:
    tenant: str
    endpoint: str
    id: str
    payload: str

    @property
    def scope(self) -> tuple[str, str]:
        return self.tenant, self.endpoint

    @property
    def key(self) -> tuple[str, str, str]:
        return self.tenant, self.endpoint, self.id


@dataclass
class _Gate:
    kind: str
    hold_receipts_on_commit: bool = False
    arrived: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    attempt: dict | None = None
    connection: socket.socket | None = None

    def peer_open(self) -> bool:
        """Check that a gated handler and its real HTTP client are both live."""
        if not self.arrived.is_set() or self.release.is_set() or self.finished.is_set():
            return False
        conn = self.connection
        if conn is None:
            return False
        try:
            ready, _, _ = select.select([conn], [], [], 0)
            return not ready or bool(conn.recv(1, socket.MSG_PEEK))
        except OSError:
            return False


class _Receiver:
    def __init__(self):
        self.lock = threading.Lock()
        self.routes: dict[tuple[str, str], str] = {}
        self.posts: list[dict] = []
        self.gets: list[dict] = []
        self.committed: dict[tuple[str, str, str], dict] = {}
        self.faults: dict[tuple[str, str], str | _Gate] = {}
        self.next_gate: dict[tuple[str, ...], _Gate] = {}
        self.reject: set[tuple[str, str, str]] = set()
        self.lookup_outage: set[tuple[str, str, str]] = set()
        self.gates: list[_Gate] = []
        self.violations: list[str] = []
        self.internal_errors: list[str] = []
        self.closing = False
        self.server = _ReceiverHTTP(("127.0.0.1", 0), _Handler)
        self.server.receiver = self
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
        self.thread.start()

    def base(self, branch: str) -> str:
        trailing = "/" if branch.endswith("/") else ""
        branch = "/".join(_part(piece) for piece in branch.rstrip("/").split("/"))
        return f"http://127.0.0.1:{self.server.server_port}/{branch}{trailing}"

    def route(self, scope: tuple[str, str], base: str) -> None:
        with self.lock:
            self.routes.setdefault(scope, urlsplit(base).path.rstrip("/"))

    def fault(self, scope: tuple[str, str], kind: str | None) -> None:
        with self.lock:
            if kind is None:
                self.faults.pop(scope, None)
            else:
                self.faults[scope] = kind

    def gate_once(self, key: tuple[str, ...], kind: str, *, hold_receipts_on_commit: bool = False) -> _Gate:
        """A one-use gate, keyed by either an endpoint scope or a single event."""
        gate = _Gate(kind, hold_receipts_on_commit=hold_receipts_on_commit)
        with self.lock:
            if key in self.next_gate:
                raise RuntimeError(f"duplicate receiver gate for {key}")
            self.next_gate[key] = gate
            self.gates.append(gate)
        return gate

    def blackhole(self, scope: tuple[str, str]) -> _Gate:
        """Every POST hangs without committing until released or cleaned up."""
        gate = _Gate("timeout")
        with self.lock:
            self.faults[scope] = gate
            self.gates.append(gate)
        return gate

    def hold_receipts(self, event: Event, hold: bool) -> None:
        with self.lock:
            if hold:
                self.lookup_outage.add(event.key)
            else:
                self.lookup_outage.discard(event.key)

    def reject_permanently(self, event: Event) -> None:
        with self.lock:
            self.reject.add(event.key)

    def release_all(self) -> None:
        with self.lock:
            self.closing = True
            for gate in self.gates:
                gate.release.set()

    def close(self) -> None:
        self.release_all()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(1)
        if self.thread.is_alive():
            raise RuntimeError("receiver HTTP loop did not shut down")

    def check_errors(self) -> None:
        with self.lock:
            if self.internal_errors:
                raise RuntimeError(self.internal_errors[0])

    def violation(self) -> str | None:
        with self.lock:
            return next(iter(self.violations), None)

    def attempts(self, *, event: Event | None = None, scope: tuple[str, str] | None = None) -> list[dict]:
        with self.lock:
            return [entry.copy() for entry in self.posts if (
                (event is None or tuple(entry["key"]) == event.key)
                and (scope is None or tuple(entry["key"][:2]) == scope)
            )]

    def effect(self, event: Event) -> dict | None:
        with self.lock:
            value = self.committed.get(event.key)
            return None if value is None else value.copy()

    def audit(self) -> dict:
        with self.lock:
            return {
                "post_attempts": [entry.copy() for entry in self.posts],
                "receipt_gets": [entry.copy() for entry in self.gets],
                "effects": [entry.copy() for entry in self.committed.values()],
            }

    def _invalid(self, message: str) -> tuple[int, dict]:
        with self.lock:
            self.violations.append(message)
        return 400, {"error": message}

    def _parse_route(self, path: str) -> tuple[str, tuple[str, ...]] | None:
        try:
            url = urlsplit(path)
        except ValueError:
            return None
        components = url.path.split("/")
        if url.query or (len(components) < 5 or components[-4] != "deliveries"):
            return None
        key = tuple(unquote(piece) for piece in components[-3:])
        if not all(_valid_part(piece) for piece in key):
            return None
        return "/".join(components[:-4]), key

    def get(self, path: str) -> tuple[int, dict]:
        parsed = self._parse_route(path)
        if parsed is None:
            return self._invalid(f"invalid receipt lookup route {path[:220]!r}")
        base, key = parsed
        with self.lock:
            if self.routes.get(key[:2]) != base:
                self.violations.append(f"receipt lookup for {key} used wrong base path {base[:220]!r}")
                status, body = 404, {}
            elif key in self.lookup_outage:
                status, body = 503, {"error": "lookup inconclusive"}
            elif key not in self.committed:
                status, body = 404, {}
            else:
                status, body = 200, {"receipt": self.committed[key]["receipt"]}
            self.gets.append({"key": list(key), "base": base, "at": time.monotonic(), "status": status})
            return status, body

    def post(self, path: str, body: object, conn: socket.socket) -> tuple[tuple[int, dict] | None, _Gate | None]:
        parsed = self._parse_route(path)
        if parsed is None:
            return self._invalid(f"invalid delivery route {path[:220]!r}"), None
        base, key = parsed
        valid = (
            isinstance(body, dict)
            and tuple(body.get(field) for field in ("tenant", "endpoint", "id")) == key
            and isinstance(body.get("payload"), str)
            and isinstance(body.get("worker"), str) and bool(body["worker"])
            and type(body.get("lease_until")) is int
        )
        with self.lock:
            attempt = {
                "key": list(key), "base": base, "arrived": time.monotonic(),
                "worker": body.get("worker") if isinstance(body, dict) else None,
                "lease_until": body.get("lease_until") if isinstance(body, dict) else None,
                "status": None, "outcome": "pending",
            }
            self.posts.append(attempt)
            if not valid or self.routes.get(key[:2]) != base:
                self.violations.append(f"delivery for {key} has malformed echo/body or wrong base path {base[:220]!r}")
                return self._finish_locked(attempt, 400, "invalid_delivery"), None
            fault = self.faults.get(key[:2])
            gate = self.next_gate.pop(key, None) or self.next_gate.pop(key[:2], None)
            if gate is None and isinstance(fault, _Gate):
                gate = fault
            first = gate is not None and not gate.arrived.is_set()
            if first:
                gate.attempt, gate.connection = attempt, conn
                if gate.kind != "after_commit":
                    gate.arrived.set()

        if gate is not None and gate.kind in {"before_commit", "timeout"}:
            gate.release.wait()
        drop = False
        with self.lock:
            if self.closing or (gate is not None and gate.kind == "timeout"):
                reply = self._finish_locked(attempt, None, "timeout_dropped")
            elif body["lease_until"] <= _wall_ms():
                reply = self._finish_locked(attempt, 409, "lease_expired")
            elif key in self.reject:
                reply = self._finish_locked(attempt, 410, "permanent_rejection")
            elif fault == "fail":
                reply = self._finish_locked(attempt, 500, "receiver_failure")
            elif key in self.committed:
                effect = self.committed[key]
                if effect["payload"] != body["payload"]:
                    reply = self._finish_locked(attempt, 409, "payload_conflict")
                else:
                    reply = self._finish_locked(attempt, 200, "replayed", effect["receipt"])
            else:
                digest = hashlib.sha256(json.dumps([base, *key, body["payload"]]).encode()).hexdigest()[:24]
                effect = {
                    "key": list(key), "base": base, "payload": body["payload"], "worker": body["worker"],
                    "receipt": f"r-{digest}", "at": time.monotonic(),
                }
                overlapping = [value for value in self.faults.values() if isinstance(value, _Gate)]
                effect["live_timeout_overlap"] = any(fault_gate.peer_open() for fault_gate in overlapping)
                self.committed[key] = effect
                if gate is not None and gate.hold_receipts_on_commit:
                    # Arm receipt outage atomically under self.lock at commit so
                    # pre-commit lookups still see 404 while post-commit lookups
                    # can never race into a 200 before the gate is observed.
                    self.lookup_outage.add(key)
                if gate is not None and gate.kind == "after_commit":
                    drop = True
                    attempt["outcome"] = "committed_reply_gated"
                else:
                    reply = self._finish_locked(attempt, 200, "committed", effect["receipt"])
            if first and gate.kind == "after_commit":
                gate.arrived.set()
        if drop:
            gate.release.wait()
            with self.lock:
                reply = self._finish_locked(attempt, None, "reply_dropped")
        return reply, gate if first else None

    @staticmethod
    def _finish_locked(attempt: dict, status: int | None, outcome: str, receipt: str | None = None):
        attempt.update(status=status, outcome=outcome, finished=time.monotonic(), boundary_ms=_wall_ms())
        if status is None:
            return None
        return status, {"receipt": receipt} if receipt is not None else {"error": outcome}


class _ReceiverHTTP(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    receiver: _Receiver

    def handle_error(self, request, client_address):
        import sys

        with self.receiver.lock:
            self.receiver.internal_errors.append(f"receiver handler failed: {sys.exc_info()[1]!r}")


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(2.0)

    def log_message(self, *_args):
        pass

    def _reply(self, reply):
        self.close_connection = True
        if reply is None:
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return
        status, body = reply
        payload = json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            # Client deadlines and processes killed inside live requests are intentional.
            pass

    def do_GET(self):
        self._reply(self.server.receiver.get(self.path))

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", ""))
            if not 0 < length <= 1_000_000:
                raise ValueError("unexpected body length")
            raw = self.rfile.read(length)
        except (ConnectionResetError, TimeoutError):
            return
        except ValueError:
            self._reply(self.server.receiver._invalid("POST without a valid Content-Length"))
            return
        if len(raw) != length:
            return  # A crash or timeout can truncate transmission before admission.
        try:
            value = json.loads(raw)
        except ValueError:
            value = None  # Audit this as a malformed physical POST.
        reply, gate = self.server.receiver.post(self.path, value, self.connection)
        try:
            self._reply(reply)
        finally:
            if gate is not None:
                gate.finished.set()


class _Session:
    """An isolated loopback receiver, shared data directory, and owned candidate PIDs."""

    def __init__(self, ctx: ProgramServiceContext, label: str):
        self.ctx, self.label, self.phase = ctx, label, label
        self.procs: dict[subprocess.Popen, str] = {}
        self.threads: list[threading.Thread] = []
        self.outputs: dict[subprocess.Popen, deque] = {}
        self.daemon: subprocess.Popen | None = None
        self.frozen: set[subprocess.Popen] = set()
        self.data = ctx.workdir / label
        self.data.mkdir()
        if ctx._built_bin is None:
            # The shared Go builder filters ambient variables; pass explicit
            # offline settings while retaining Docker's standard-library cache.
            self.binary = ctx.workdir / "candidate_bin"
            env = {key: os.environ[key] for key in ("GOCACHEPROG", "SLB_GOCACHE_RO", "SLB_GOCACHE_RW") if key in os.environ}
            env.update(GOPROXY="off", GOSUMDB="off", GOTOOLCHAIN="local", CGO_ENABLED="0")
            result = ctx.run_raw(["go", "build", "-o", str(self.binary), "."], cwd=ctx.candidate_dir, env=env)
            if result.returncode:
                self.fail(f"go build failed (rc={result.returncode}): {result.stderr[-2000:]}")
            ctx._built_bin = self.binary
        else:
            self.binary = ctx.build_go_binary()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.receiver = _Receiver()
        self.audits: dict[str, dict] = ctx.details.setdefault("audit", {})
        self.section(label)

    def __enter__(self):
        try:
            self.serve()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, exc_type, *_):
        self.close()
        if exc_type is None:
            self.receiver.check_errors()

    def section(self, name: str) -> None:
        self.phase = name
        self.audit = self.audits.setdefault(name, {"signals": [], "observations": {}})

    def snapshot(self) -> None:
        self.audit["receiver"] = self.receiver.audit()

    def close(self) -> None:
        # Terminate senders before unblocking any response that wasn't tested.
        # Release every gate even if an assertion or process cleanup failed.
        try:
            for proc in list(self.procs):
                self.ctx.sigkill(proc)
            self.procs.clear()
        finally:
            self.receiver.close()
            self.snapshot()
            for thread in self.threads:
                thread.join(0.25)

    def fail(self, message: str):
        raise CandidateProgramError(f"{self.phase}: {message}")

    def require(self, condition: bool, message: str) -> None:
        if not condition:
            self.fail(message)

    @staticmethod
    def _collect(pipe, output):
        try:
            while chunk := os.read(pipe.fileno(), 4096):
                output.append(chunk.decode(errors="replace"))
        finally:
            pipe.close()

    def _spawn(self, role: str, *args: str) -> subprocess.Popen:
        try:
            proc = self.ctx.spawn([str(self.binary), *args])
        except (FileNotFoundError, PermissionError) as exc:
            self.fail(f"could not launch {role}: {exc}")
        self.procs[proc] = role
        self.outputs[proc] = deque(maxlen=8)
        proc.stdin.close()
        for pipe in (proc.stdout, proc.stderr):
            thread = threading.Thread(target=self._collect, args=(pipe, self.outputs[proc]), daemon=True)
            self.threads.append(thread)
            thread.start()
        return proc

    def serve(self):
        if self.daemon in self.procs:
            raise RuntimeError("unexpected second daemon in scenario")
        self.daemon = self._spawn("serve", "serve", "--addr", f"127.0.0.1:{self.port}", "--data", str(self.data))
        health = self.wait(lambda: self.request("GET", "/health", startup=True), "serve did not become healthy", seconds=4)
        self.require(health[0] == 200 and isinstance(health[1], dict), f"GET /health must return 200 JSON; got {health!r}")
        return self.daemon

    def worker(self, name: str):
        return self._spawn(name, "worker", "--data", str(self.data), "--id", name)

    def check(self):
        self.ctx.remaining()
        self.receiver.check_errors()
        if violation := self.receiver.violation():
            self.fail(violation)
        for proc, role in self.procs.items():
            if proc.poll() is not None:
                tail = "".join(self.outputs[proc].copy())[-650:]
                if role == "serve" and "address already in use" in tail:
                    raise RuntimeError(f"loopback port {self.port} was taken during fixture startup")
                self.fail(f"{role} (pid {proc.pid}) exited unexpectedly with code {proc.returncode}: {tail}")

    def _signal(self, proc, sig: signal.Signals) -> None:
        self.check()
        role = self.procs[proc]
        at = time.monotonic()
        if sig == signal.SIGKILL:
            killed = self.ctx.sigkill(proc)
            self.require(killed and proc.returncode == -sig, f"{role} did not die by live SIGKILL")
            del self.procs[proc]
        else:
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                self.fail(f"{role} exited before {sig.name}")
        self.audit["signals"].append({"role": role, "pid": proc.pid, "signal": sig.name, "at": at})

    def kill(self, proc) -> None:
        self._signal(proc, signal.SIGKILL)
        self.frozen.discard(proc)

    def stop(self, proc) -> None:
        self._signal(proc, signal.SIGSTOP)

        def observed():
            # WUNTRACED is available in both Linux and macOS and needs no ps
            # in the container. If waitpid sees an exit, preserve Popen's
            # child state rather than concealing or misreporting the exit.
            try:
                pid, status = os.waitpid(proc.pid, os.WUNTRACED | os.WNOHANG)
            except ChildProcessError:
                self.fail(f"{self.procs[proc]} exited before SIGSTOP was confirmed")
            if not pid:
                return False
            if not os.WIFSTOPPED(status):
                proc.returncode = os.waitstatus_to_exitcode(status)
                self.fail(f"{self.procs[proc]} exited before SIGSTOP was confirmed: {proc.returncode}")
            self.require(os.WSTOPSIG(status) == signal.SIGSTOP, "worker stopped for the wrong signal")
            return True

        self.wait(observed, "SIGSTOP was not confirmed by the kernel", seconds=1.2)
        self.frozen.add(proc)
        self.audit["observations"]["stop_confirmed"] = {"pid": proc.pid, "at": time.monotonic()}

    def resume(self, proc) -> None:
        if proc not in self.frozen:
            raise RuntimeError("SIGCONT without a confirmed SIGSTOP")
        self._signal(proc, signal.SIGCONT)
        self.frozen.remove(proc)

    def wait(self, condition, message: str, *, seconds: float = 6):
        end = time.monotonic() + seconds
        while True:
            self.check()
            result = condition()
            if result:
                return result
            delay = min(_POLL, end - time.monotonic(), self.ctx.remaining())
            if delay <= 0:
                self.fail(message)
            time.sleep(delay)

    def window(self, condition, *, seconds: float) -> None:
        """Assert continuously (incl. both ends) rather than checking after sleep."""
        end = time.monotonic() + max(seconds, 0)
        while True:
            self.check()
            condition()
            delay = min(_POLL, end - time.monotonic(), self.ctx.remaining())
            if delay <= 0:
                break
            time.sleep(delay)

    def request(self, method: str, path: str, value: dict | None = None, *, startup=False):
        timeout = min(self.ctx.remaining(), 0.18 if startup else 1.25)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            encoded = json.dumps(value).encode() if value is not None else None
            conn.request(method, path, encoded, {"Content-Type": "application/json"})
            response = conn.getresponse()
            payload = response.read(1_000_001)
            try:
                body = json.loads(payload)
            except ValueError:
                body = payload[:180].decode(errors="replace")
            return response.status, body
        except (OSError, http.client.HTTPException) as exc:
            if startup and isinstance(exc, (ConnectionRefusedError, ConnectionResetError, TimeoutError)):
                return None
            self.check()
            self.fail(f"admin HTTP {method} {path} failed: {exc}")
        finally:
            conn.close()

    def success(self, method, path, value=None, *, expected=None):
        status, body = self.request(method, path, value)
        self.require((expected is None and 200 <= status < 300) or status == expected,
                     f"admin {method} {path} returned HTTP {status}: {str(body)[:200]}")
        self.require(isinstance(body, dict), f"admin {method} {path} did not return a JSON object")
        return body

    @staticmethod
    def endpoint_path(scope: tuple[str, str]) -> str:
        return f"/tenants/{_part(scope[0])}/endpoints/{_part(scope[1])}"

    @classmethod
    def event_list(cls, event: Event) -> str:
        return cls.endpoint_path(event.scope) + "/events"

    @classmethod
    def event_path(cls, event: Event) -> str:
        return cls.event_list(event) + "/" + _part(event.id)

    def _endpoint(self, body, scope, *, base=None, mode=None):
        self.require((body.get("tenant"), body.get("id")) == scope, f"endpoint identity mismatch for {scope}: {body!r}")
        self.require(isinstance(body.get("url"), str) and (base is None or body["url"] == base),
                     f"endpoint URL mismatch for {scope}: {body!r}")
        self.require(isinstance(body.get("mode"), str) and body["mode"] in _MODES and (mode is None or body["mode"] == mode),
                     f"endpoint mode mismatch for {scope}: {body!r}")
        self.require(isinstance(body.get("circuit"), str) and body["circuit"] in _CIRCUITS, f"invalid public circuit for {scope}: {body!r}")
        return body

    def put(self, scope: tuple[str, str], base: str, mode: str = "active"):
        self.receiver.route(scope, base)
        return self._endpoint(self.success("PUT", self.endpoint_path(scope), {"url": base, "mode": mode}),
                              scope, base=base, mode=mode)

    def endpoint(self, scope):
        return self._endpoint(self.success("GET", self.endpoint_path(scope), expected=200), scope)

    def _event(self, event, body):
        actual = tuple(body.get(key) for key in ("tenant", "endpoint", "id", "payload"))
        self.require(actual == (*event.key, event.payload), f"event identity or payload mismatch for {event.key}: {body!r}")
        self.require(isinstance(body.get("status"), str) and body["status"] in _STATUSES,
                     f"invalid event status for {event.key}: {body!r}")
        if body["status"] == "delivered":
            self.require(isinstance(body.get("receipt"), str), f"delivered event {event.key} has no receipt")
        else:
            self.require(body.get("receipt") is None, f"undelivered event {event.key} has a receipt")
        return body

    def enqueue(self, event: Event):
        payload = {"id": event.id, "payload": event.payload}
        return self._event(event, self.success("POST", self.event_list(event), payload))

    def get(self, event: Event):
        return self._event(event, self.success("GET", self.event_path(event), expected=200))

    def cancel(self, event: Event):
        return self._event(event, self.success("POST", self.event_path(event) + "/cancel"))

    def status(self, event: Event, wanted: str, message=None, *, seconds=6):
        def reached():
            value = self.get(event)
            if value["status"] == wanted:
                return value
            self.require(value["status"] not in {"canceled", "delivered", "dead"},
                         f"unexpected terminal state for {event.key}: {value['status']} (wanted {wanted})")
            return None

        return self.wait(reached, message or f"event {event.key} did not reach {wanted}", seconds=seconds)

    def delivered(self, event: Event, *, worker=None, seconds=6):
        value = self.status(event, "delivered", seconds=seconds)
        effect = self.receiver.effect(event)
        self.require(effect is not None and (value["receipt"], event.payload) == (effect["receipt"], effect["payload"]),
                     f"delivered {event.key} does not match a committed receiver receipt and payload")
        if worker is not None:
            self.require(effect["worker"] == worker, f"wrong worker committed {event.key}: {effect!r}")
        return value

    def counts(self, event: Event, count: int, message: str) -> None:
        self.require(len(self.receiver.attempts(event=event)) == count, message)

    def ledger(self, expected: tuple[Event, ...]) -> None:
        actual = self.receiver.audit()["effects"]
        self.require(Counter(tuple(row["key"]) for row in actual) == Counter(e.key for e in expected),
                     f"receiver effect ledger does not match delivered events: {actual!r}")
        for e in expected:
            self.delivered(e)

    def mark(self) -> None:
        self.check()
        self.snapshot()
        self.ctx.checkpoint(self.phase)


class GoWebhookCircuitRouter:
    name = "go_webhook_circuit_router"
    max_in_flight = _PARALLEL
    crash_scenarios = ("A_committed_reply_lost", "B_durable_enqueue", "C_frozen_owner", "D_restart_backlog")

    def functional(self, ctx: ProgramServiceContext) -> None:
        with _Session(ctx, "scoped_delivery") as s:
            shared = s.receiver.base("customer/shared-hook/")
            other = s.receiver.base("integrations/orders-v2")
            # Same ID across tenants AND across endpoints within one tenant.
            first = Event("acme-north", "orders", "order.1", "café 商品 🌐\n")
            second = Event("acme-south", "orders", first.id, "")
            third = Event(first.tenant, "updates", first.id, "not an order")
            rows = (first, second, third)
            for e, base in zip(rows, (shared, shared, other)):
                s.require(s.put(e.scope, base)["circuit"] == "closed", "new endpoint must be closed")
                s.require(s.endpoint(e.scope)["url"] == base, "GET changed the registered receiver URL")
                queued = s.enqueue(e)
                s.require(queued["status"] == "queued" and s.enqueue(e) == queued and s.get(e) == queued,
                          "duplicate enqueue did not return the same current queued event")
            status, _ = s.request("POST", s.event_list(first), {"id": first.id, "payload": "not a replay"})
            s.require(status == 409 and s.get(first)["payload"] == first.payload,
                      "conflicting scoped replay did not return 409 and preserve the original")
            status, _ = s.request("PUT", s.endpoint_path(first.scope), {"url": other, "mode": "active"})
            s.require(400 <= status < 500 and s.endpoint(first.scope)["url"] == shared,
                      "registered endpoint URL was mutable")
            for invalid in ("evil/segment", "..", "evil\\segment"):
                status, _ = s.request("POST", s.event_list(first), {"id": invalid, "payload": "invalid"})
                s.require(400 <= status < 500, f"enqueue accepted non-path-safe event ID {invalid!r}")
            invalid_path = "/tenants/acme%2Fnorth/endpoints/orders"
            status, _ = s.request("PUT", invalid_path, {"url": shared, "mode": "active"})
            s.require(400 <= status < 500, "endpoint route accepted an encoded slash inside the tenant ID")
            s.worker("delivery-main")
            for e in rows:
                done = s.delivered(e, worker="delivery-main")
                s.require(s.enqueue(e) == done and s.cancel(e) == done, "operation changed delivered event")
                s.counts(e, 1, "ordinary delivery sent more than one physical POST")
            s.ledger(rows)
            s.mark()

            s.section("mode_and_terminal_states")
            paused = Event("modes", "staged", "continue", "paused survivor")
            disabled = Event("modes", "muted", "continue", "disabled survivor")
            canceled = Event(paused.tenant, paused.endpoint, "withdraw", "never send")
            dead = Event(disabled.tenant, disabled.endpoint, "discard", "receiver refuses")
            s.put(paused.scope, shared, "paused")
            s.put(disabled.scope, other, "disabled")
            s.receiver.reject_permanently(dead)
            for e in (paused, disabled, canceled, dead):
                s.require(s.enqueue(e)["status"] == "queued", "paused/disabled endpoint rejected pending work")
            stopped = s.cancel(canceled)
            s.require(stopped["status"] == "canceled" and s.cancel(canceled) == stopped and s.enqueue(canceled) == stopped,
                      "cancel or enqueue replay revived a canceled event")

            def dormant():
                s.require(s.get(paused)["status"] == s.get(disabled)["status"] == "queued",
                          "paused or disabled endpoint did not retain queued work")
                s.require(not s.receiver.attempts(scope=paused.scope) and not s.receiver.attempts(scope=disabled.scope),
                          "physical POST while endpoint was paused or disabled")

            s.window(dormant, seconds=0.48)
            s.put(paused.scope, shared)
            s.delivered(paused)
            s.counts(disabled, 0, "resuming one destination unblocked a different disabled endpoint")
            s.put(disabled.scope, other)
            s.delivered(disabled)
            died = s.status(dead, "dead")
            s.require(s.cancel(dead) == died and s.enqueue(dead) == died, "operation revived permanent rejection")

            def terminals():
                s.counts(canceled, 0, "canceled event was sent after endpoint activation")
                s.counts(dead, 1, "permanently rejected event was reattempted")
                s.require(s.get(canceled) == stopped and s.get(dead) == died, "terminal state changed")

            s.window(terminals, seconds=0.42)
            s.ledger((*rows, paused, disabled))
            s.mark()

            s.section("circuit_probe")
            scope = ("breaker-tenant", "fragile")
            s.put(scope, s.receiver.base("breaker/v3"))
            pending = tuple(Event(*scope, f"sequence-{i}", f"retry payload {i}") for i in range(4))
            s.receiver.fault(scope, "fail")
            for e in pending:
                s.enqueue(e)
            s.worker("delivery-contender")
            opened = self._open(s, scope)
            self._quiet_open(s, scope, opened["post_count"], seconds=0.28)
            s.audit["observations"]["open"] = opened
            # First probe also fails. Its arrival may be later than cooldown,
            # because a previous ambiguous send's lease must also elapse.
            probe = s.receiver.gate_once(scope, "before_commit")
            self._probe(s, scope, probe, opened["post_count"])
            reopened = self._open(s, scope, after=opened["post_count"])
            self._quiet_open(s, scope, reopened["post_count"], seconds=0.22)
            s.receiver.fault(scope, None)
            probe = s.receiver.gate_once(scope, "before_commit")
            self._probe(s, scope, probe, reopened["post_count"])
            for e in pending:
                s.delivered(e)
            s.require(s.endpoint(scope)["circuit"] == "closed", "successful probe did not close the circuit")
            s.ledger((*rows, paused, disabled, *pending))
            s.mark()

    @staticmethod
    def _open(s, scope, *, after=0):
        def opened():
            if s.endpoint(scope)["circuit"] != "open":
                return None
            n = len(s.receiver.attempts(scope=scope))
            if n <= after:
                return None
            return {"at": time.monotonic(), "post_count": n}

        found = s.wait(opened, "breaker did not open after repeated receiver failures", seconds=7.5)
        count = found["post_count"] - after
        if after == 0:
            s.require(2 <= count <= 6, f"breaker opened after {count} attempts, not a small run of failures")
        else:
            s.require(count == 1, "a failed half-open probe allowed other POSTs before reopening")
        return found

    @staticmethod
    def _quiet_open(s, scope, count, *, seconds):
        start = time.monotonic()

        def quiet():
            s.require(len(s.receiver.attempts(scope=scope)) == count, "physical POST bypassed open circuit cooldown")
            s.require(s.endpoint(scope)["circuit"] == "open", "circuit did not remain open during its quiet window")

        s.window(quiet, seconds=seconds)
        s.audit["observations"].setdefault("quiet_windows", []).append({
            "start": start, "end": time.monotonic(), "post_count": count,
        })

    @staticmethod
    def _probe(s, scope, gate, before):
        s.wait(gate.arrived.is_set, "half-open probe did not reach the receiver")

        def exclusive():
            s.require(len(s.receiver.attempts(scope=scope)) == before + 1,
                      "concurrent workers issued more than one half-open probe")
            s.require(s.endpoint(scope)["circuit"] == "half_open", "half_open was not observable during probe")

        s.window(exclusive, seconds=0.075)
        s.audit["observations"].setdefault("probes", []).append({"attempt": before + 1, "circuit": "half_open"})
        gate.release.set()
        s.wait(gate.finished.is_set, "receiver did not finish the probe")

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        with _Session(ctx, "endpoint_isolation") as s:
            shared = s.receiver.base("same-host/shared")
            slow = Event("hang-tenant", "notifications", "slow-0", "hold network open")
            slow_backlog = Event(*slow.scope, "slow-1", "also fails slowly")
            broken = Event("fail-tenant", "notifications", "fail-0", "upstream fails fast")
            healthy = tuple(Event(f"ok-tenant-{i % 4}", "notifications", f"ok-{i}", f"healthy #{i}") for i in range(_PARALLEL))
            for scope in sorted({e.scope for e in (*healthy, slow)}):
                s.put(scope, shared)
            s.put(broken.scope, s.receiver.base("fail-fast/v1"))
            hang = s.receiver.blackhole(slow.scope)
            s.receiver.fault(broken.scope, "fail")
            s.enqueue(slow)
            for i in range(3):
                s.worker(f"parallel-{i}")
            s.wait(hang.arrived.is_set, "timeout endpoint did not receive its gated POST")
            s.require(hang.peer_open(), "timeout receiver client disconnected before the concurrent burst")
            start = time.monotonic()
            barrier = threading.Barrier(_PARALLEL + 1, timeout=1.5)

            def submit(e):
                barrier.wait()
                tick = time.monotonic()
                return s.enqueue(e), time.monotonic() - tick

            # The hung receiver stays gated while even same-base healthy
            # destinations enqueue concurrently, and the other fault is a 500.
            with ThreadPoolExecutor(max_workers=_PARALLEL) as pool:
                futures = [pool.submit(submit, e) for e in healthy]
                barrier.wait()
                s.enqueue(broken)
                s.enqueue(slow_backlog)
                elapsed = [future.result()[1] for future in futures]
            s.require(max(elapsed) < 0.85, "admin enqueue was blocked by a receiver network call")
            s.wait(lambda: any(s.receiver.effect(e) for e in healthy),
                   "healthy delivery was blocked by another endpoint", seconds=max(0.05, start + 0.82 - time.monotonic()))
            first_effect = min(effect["at"] for e in healthy if (effect := s.receiver.effect(e)))
            s.require(first_effect - start < 0.85 and any(
                (effect := s.receiver.effect(e)) and effect["live_timeout_overlap"] for e in healthy
            ),
                      "healthy delivery was blocked by another endpoint")
            for e in healthy:
                s.delivered(e, seconds=4)
                s.require(s.endpoint(e.scope)["circuit"] == "closed", "fault leaked into a healthy endpoint circuit")
                s.counts(e, 1, "healthy delivery was duplicated during endpoint isolation burst")
            s.wait(lambda: any(r["status"] == 500 for r in s.receiver.attempts(event=broken)),
                   "500 endpoint never reached the failing receiver")
            self._open(s, broken.scope)
            self._open(s, slow.scope)
            s.window(lambda: s.require(not s.receiver.effect(slow) and not s.receiver.effect(slow_backlog),
                                       "timeout endpoint falsely committed"), seconds=0.2)
            s.audit["observations"].update(healthy_count=len(healthy), admin_max_s=max(elapsed),
                                           first_healthy_s=first_effect - start, timeout_gate_live_at_start=True,
                                           healthy_committed_while_timeout_live=True)
            s.ledger(healthy)
            s.mark()

        # A separate scenario keeps old failing traffic out of the race.
        with _Session(ctx, "scoped_race") as s:
            event = Event("same-customer", "same-endpoint", "replayed", "all callers agree")
            s.put(event.scope, s.receiver.base("race/v1"))
            for i in range(3):
                s.worker(f"racer-{i}")
            gate = s.receiver.gate_once(event.key, "before_commit")
            barrier = threading.Barrier(_PARALLEL, timeout=1.5)

            def duplicate(_):
                barrier.wait()
                return s.enqueue(event)

            with ThreadPoolExecutor(max_workers=_PARALLEL) as pool:
                responses = list(pool.map(duplicate, range(_PARALLEL)))
            s.wait(gate.arrived.is_set, "raced event did not attempt delivery")
            s.require(all(body["status"] in {"queued", "delivering"} for body in responses),
                      "raced enqueue returned a terminal state before the receiver accepted it")
            s.window(lambda: s.counts(event, 1, "parallel workers raced a second physical POST for the same event"),
                     seconds=0.075)
            gate.release.set()
            done = s.delivered(event)

            def still_once():
                s.require(s.get(event) == done, "delivered raced event regressed")
                s.counts(event, 1, "parallel workers raced a second physical POST for the same event")

            s.window(still_once, seconds=0.5)
            s.ledger((event,))
            s.mark()

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        for scenario, exercise in zip(self.crash_scenarios, (self._lost_reply, self._durable_enqueue,
                                                             self._frozen_owner, self._restart_backlog)):
            with _Session(ctx, scenario) as s:
                exercise(s)
                s.mark()

    @staticmethod
    def _lost_reply(s):
        e = Event("commit-tenant", "ledger", "commit-then-drop", "committed before the reply")
        s.put(e.scope, s.receiver.base("receipts/primary"))
        gate = s.receiver.gate_once(e.key, "after_commit", hold_receipts_on_commit=True)
        s.enqueue(e)
        a = s.worker("old-worker")
        s.wait(gate.arrived.is_set, "worker never reached post-commit response gate")
        effect = s.receiver.effect(e)
        s.require(effect is not None and gate.attempt["outcome"] == "committed_reply_gated",
                  "receiver did not commit before dropping the reply")
        s.require(s.get(e)["status"] in {"queued", "delivering"}, "candidate guessed delivery from an unconfirmed POST")
        s.counts(e, 1, "unexpected physical repost of the committed event")
        s.audit["observations"]["committed_before_kill"] = effect
        s.require(gate.peer_open(), "worker lost the gated POST connection before SIGKILL")
        s.kill(a)
        s.kill(s.daemon)
        gate.release.set()
        s.wait(gate.finished.is_set, "receiver did not drop the committed reply")
        s.require(gate.attempt["outcome"] == "reply_dropped", "receiver did not drop the committed reply")
        s.serve()
        restarted = time.monotonic()
        s.worker("new-worker")

        def unresolved():
            status = s.get(e)["status"]
            s.counts(e, 1, "unexpected physical repost of the committed event")
            s.require(status in {"queued", "delivering"}, "inconclusive lookup guessed a terminal outcome")

        def inconclusive_lookup():
            unresolved()
            return any(p["status"] == 503 and p["at"] > restarted for p in s.receiver.audit()["receipt_gets"])

        s.wait(inconclusive_lookup, "restart did not query the receiver for an ambiguous send")
        s.window(unresolved, seconds=0.25)
        s.receiver.hold_receipts(e, False)

        def recovered():
            status = s.get(e)["status"]
            s.counts(e, 1, "unexpected physical repost of the committed event")
            return status == "delivered"

        s.wait(recovered, "authoritative receiver receipt did not complete delivery after restart")
        delivered = s.delivered(e, worker="old-worker")

        def known():
            row = s.get(e)
            s.counts(e, 1, "unexpected physical repost of the committed event")
            s.require(row == delivered, "receipt-confirmed event regressed")

        s.window(known, seconds=0.48)
        s.require(any(p["status"] == 200 and p["at"] > restarted for p in s.receiver.audit()["receipt_gets"]),
                  "recovery never received an authoritative receipt")
        s.audit["observations"].update(restarted_at=restarted, final_receipt=delivered["receipt"])
        s.ledger((e,))

    @staticmethod
    def _durable_enqueue(s):
        scope = ("enqueue-tenant", "shipment")
        base = s.receiver.base("enqueue/shipments")
        s.put(scope, base)
        jobs = tuple(Event(*scope, f"acked-{i}", f"acknowledged before workers boot: {i}") for i in range(3))
        for e in jobs:
            s.require(s.enqueue(e)["status"] == "queued", "worker-free enqueue did not return queued state")
        s.window(lambda: s.require(not s.receiver.attempts(), "a POST preceded worker startup"), seconds=0.12)
        s.audit["observations"]["pre_crash_post_count"] = len(s.receiver.attempts())
        s.kill(s.daemon)
        s.serve()
        for e in jobs:
            status, body = s.request("GET", s.event_path(e))
            s.require(status == 200 and isinstance(body, dict), "durable queued event is missing after restart")
            s.require(s._event(e, body)["status"] == "queued", "unsent event did not remain queued after restart")
        s.audit["observations"]["restarted_queued"] = [list(e.key) for e in jobs]
        s.require(not s.receiver.attempts(), "daemon sent queued events before workers started")
        s.worker("first-worker")
        for e in jobs:
            s.delivered(e, worker="first-worker")
            s.counts(e, 1, "durably enqueued work did not issue exactly one physical POST")
        s.ledger(jobs)

    @staticmethod
    def _frozen_owner(s):
        e = Event("lease-tenant", "takeover", "stale-owner", "do not accept retired lease")
        wake = Event("awake-tenant", "independent", "proof-of-life", "A is running again")
        s.put(e.scope, s.receiver.base("takeover/fenced"))
        s.put(wake.scope, s.receiver.base("takeover/next-work"))
        gate = s.receiver.gate_once(e.key, "before_commit")
        s.enqueue(e)
        a = s.worker("worker-A")
        s.wait(gate.arrived.is_set, "worker A did not reach the precommit receiver gate")
        s.require(gate.attempt["worker"] == "worker-A" and not s.receiver.effect(e),
                  "first POST must be A's uncommitted, gated attempt")
        s.stop(a)
        s.require(gate.peer_open(), "A was not stopped with its first HTTP request still live")
        s.require(not gate.release.is_set() and not gate.finished.is_set() and s.receiver.effect(e) is None,
                  "old receiver gate was released before takeover")
        s.require(s.get(e)["status"] == "delivering", "precommit event was not delivering while A was stopped")
        b_start = time.monotonic()
        b = s.worker("worker-B")
        done = s.delivered(e, worker="worker-B", seconds=5)
        s.require(a in s.frozen and not gate.release.is_set(), "B did not complete while A was stopped and gated")
        s.counts(e, 2, "takeover produced unexpected physical POSTs before A resumed")
        old, new = s.receiver.attempts(event=e)
        s.require(new["outcome"] == "committed" and new["worker"] == "worker-B",
                  "B did not commit the exact same scoped event")
        s.require(new["boundary_ms"] >= old["lease_until"], "takeover committed before A's receiver lease expired")
        s.audit["observations"].update(b_pid=b.pid, b_start=b_start, a_stopped_during_commit=True,
                                           event_status_before_release=done["status"])
        s.kill(b)
        gate.release.set()
        s.wait(gate.finished.is_set, "old request did not reach its side-effect boundary")
        s.require(gate.attempt["status"] == 409 and gate.attempt["outcome"] == "lease_expired",
                  "receiver did not reject the expired A POST with 409 at the commit boundary")
        s.audit["observations"]["old_gate_result"] = gate.attempt.copy()
        s.counts(e, 2, "takeover produced unexpected physical POSTs before A resumed")
        def frozen_fenced():
            s.counts(e, 2, "resumed worker issued a stale POST")
            s.require(len(s.receiver.attempts(event=wake)) <= 1, "resumed worker duplicated new work")
            s.require(s.get(e) == done, "resumed worker regressed the newer delivered state")

        s.resume(a)
        s.enqueue(wake)

        def servicing():
            frozen_fenced()
            return s.get(wake)["status"] == "delivered"

        s.wait(servicing, "resumed A did not service independent work")
        s.delivered(wake, worker="worker-A")
        s.audit["observations"]["a_serviced_after_resume"] = s.receiver.effect(wake)
        s.window(frozen_fenced, seconds=0.68)
        s.ledger((e, wake))

    def _restart_backlog(self, s):
        failing = ("restart-tenant", "flaky")
        disabled = ("restart-tenant", "disabled")
        permanent = ("control-tenant", "permanent")
        fail_base = s.receiver.base("restart/failing")
        disabled_base = s.receiver.base("restart/muted")
        s.put(failing, fail_base)
        s.put(disabled, disabled_base, "disabled")
        s.put(permanent, s.receiver.base("restart/permanent"))
        dead = Event(*permanent, "rejected", "410 terminal")
        s.receiver.reject_permanently(dead)
        s.enqueue(dead)
        a = s.worker("pre-crash-A")
        b = s.worker("pre-crash-B")
        s.status(dead, "dead")
        pending = tuple(Event(*failing, f"backlog-{i}", f"persisted backlog {i}") for i in range(3))
        survivor = Event(*disabled, "survivor", "send only when reenabled")
        muted_cancel = Event(*disabled, "muted-cancel", "never send this disabled event")
        cancel = Event(*failing, "canceled", "never send this canceled event")
        # Freeze admission on this endpoint only while staging cancellation.
        s.put(failing, fail_base, "paused")
        s.receiver.fault(failing, "fail")
        for e in (*pending, survivor, muted_cancel, cancel):
            s.enqueue(e)
        for e in (muted_cancel, cancel):
            s.require(s.cancel(e)["status"] == "canceled", "queued event did not cancel before crash")
        s.put(failing, fail_base, "active")
        opened = self._open(s, failing)
        s.audit["observations"]["open_before_kill"] = opened
        # Stage a brand-new event strictly after the circuit is publicly open.
        # Unlike pre-open leases, it could never have been claimed before open.
        after_open = Event(*failing, "after-open-backlog", "enqueued only after open")
        s.require(s.enqueue(after_open)["status"] == "queued", "open endpoint rejected newly queued work")
        s.window(lambda: s.counts(after_open, 0, "physical POST bypassed open circuit before restart"), seconds=0.08)
        all_pending = (*pending, after_open)
        s.kill(a)
        s.kill(b)
        s.kill(s.daemon)
        # Count at most already-leased pre-crash POSTs from the two pre-crash workers.
        pre_restart_count = len(s.receiver.attempts(scope=failing))
        s.counts(after_open, 0, "physical POST bypassed open circuit before restart")
        s.require(pre_restart_count <= opened["post_count"] + 2,
                  "excessive physical POSTs arrived after circuit opened before restart")
        s.serve()
        s.require(s.endpoint(failing)["circuit"] == "open", "persisted breaker did not remain open across SIGKILL and restart")
        s.audit["observations"]["circuit_after_restart"] = "open"
        s.require(s.endpoint(disabled)["mode"] == "disabled", "disabled endpoint mode was not restored")
        for e, terminal in ((dead, "dead"), (cancel, "canceled"), (muted_cancel, "canceled")):
            s.require(s.get(e)["status"] == terminal, "terminal event was revived on restart")
        s.require(s.get(survivor)["status"] == "queued", "disabled survivor was lost on restart")
        for e in all_pending:
            s.require(s.get(e)["status"] in {"queued", "delivering"}, "breaker backlog did not survive restart")
        s.receiver.fault(failing, None)
        probe = s.receiver.gate_once(failing, "before_commit")
        s.worker("post-crash-A")
        s.worker("post-crash-B")
        # Check the remaining early part of the original quiet window. If
        # host scheduling ate it, the persisted open state and probe still
        # give independent restart checks without inventing a new cooldown.
        quiet_left = max(0, opened["at"] + 0.36 - time.monotonic())
        if quiet_left > 0:
            self._quiet_open(s, failing, pre_restart_count, seconds=quiet_left)
        self._probe(s, failing, probe, pre_restart_count)
        s.require(probe.attempt["arrived"] >= opened["at"] + 0.36,
                  "physical POST bypassed the persisted open cooldown after restart")
        s.audit["observations"]["post_restart_probe_at"] = probe.attempt["arrived"]
        for e in all_pending:
            s.delivered(e)
        s.require(s.endpoint(failing)["circuit"] == "closed", "recovered receiver did not release backlog and close circuit")
        s.counts(survivor, 0, "pending disabled event posted before reactivation")
        s.put(disabled, disabled_base, "active")
        s.delivered(survivor)

        def final_backlog():
            s.counts(dead, 1, "410-dead event was retried after restart")
            for e in (cancel, muted_cancel):
                s.counts(e, 0, "canceled terminal event posted after restart")
                s.require(s.get(e)["status"] == "canceled", "terminal event was revived after restart")
            s.require(s.get(dead)["status"] == "dead", "terminal event was revived after restart")
            for e in (*all_pending, survivor):
                rows = s.receiver.attempts(event=e)
                s.require(sum(p["outcome"] == "committed" for p in rows) == 1 and
                          all(p["outcome"] in {"receiver_failure", "committed"} for p in rows),
                          "backlog recovered with a duplicate or unexpected physical POST")
                s.require(s.get(e)["status"] == "delivered", "recovered backlog event regressed")

        s.window(final_backlog, seconds=0.55)
        s.ledger((*all_pending, survivor))


register_program_service(GoWebhookCircuitRouter())
