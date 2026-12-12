"""Host-controlled, real HTTP downstream gateway for local service verification.

Rules and accounting are accessible only to the host via this Python object. The
HTTP surface accepts effects and never takes fault commands or PIDs from clients.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import signal
import threading
import time
from copy import deepcopy
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Mapping

from slb.core import IRValidationError, parse_json_str


@dataclass
class DelayWindow:
    entered: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    delay_start_ts: float | None = None
    delay_end_ts: float | None = None


@dataclass(frozen=True)
class EffectStats:
    raw_calls: int = 0
    committed_effects: int = 0
    payload_hash: str | None = None
    payload: dict | None = None
    response: dict | None = None


@dataclass
class _Effect:
    payload_hash: str
    payload: dict
    raw_calls: int = 0
    response: dict | None = None

    def snapshot(self) -> EffectStats:
        return EffectStats(
            self.raw_calls, int(self.response is not None), self.payload_hash,
            deepcopy(self.payload), deepcopy(self.response),
        )


@dataclass
class _Delay:
    effect: str
    key: str | None
    target: dict
    seconds: float
    window: DelayWindow


@dataclass
class _Failure:
    mode: str
    remaining: int
    timeout_seconds: float


class _GatewayServer(ThreadingHTTPServer):
    daemon_threads = False  # server_close joins the handler threads
    request_queue_size = 64

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(2)
        return sock, address


class HttpDownstreamProxy:
    """A context-managed gateway with an idempotent ledger that survives candidate restarts.

    Counts are over well-formed calls, including conflicting payloads and injected
    failures. A key binds to its first payload even if that attempt did not commit.
    Delays, failures and kills are consumed by matching calls only.
    """

    def __init__(
        self, effects: tuple[str, ...] = ("charge", "refund"), *,
        signal_candidate: Callable[[int], None] | None = None,
    ) -> None:
        self._signal_candidate = signal_candidate
        self._effects = frozenset(effects)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._ledger: dict[tuple[str, str], _Effect] = {}
        self._delays: list[_Delay] = []
        self._failures: dict[tuple[str, str], _Failure] = {}
        self._kills: dict[tuple[str, str], tuple[str, int]] = {}
        self._server: _GatewayServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("gateway is not running")
        return f"http://127.0.0.1:{self._server.server_port}"

    def delay(
        self, effect: str, key: str | None = None, seconds: float = 0.0,
        *, target: Mapping[str, object] | None = None,
    ) -> DelayWindow:
        """Delay the next matching call by key, payload fields, or both.

        Read the start and end timestamps after their corresponding Events. Both
        timestamps come from the same monotonic clock used by the host HTTP probes.
        """
        if not (key or target) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("delay needs a key or target and a positive duration")
        rule = _Delay(effect, key, deepcopy(dict(target or {})), seconds, DelayWindow())
        with self._lock:
            self._delays.append(rule)
        return rule.window

    def fail(
        self, effect: str, key: str, mode: str = "500", count: int = 1,
        *, timeout_seconds: float = 3.0,
    ) -> None:
        if (mode not in {"500", "drop", "timeout"} or type(count) is not int or count < 1
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError("invalid gateway failure rule")
        with self._lock:
            self._failures[effect, key] = _Failure(mode, count, timeout_seconds)

    def kill_at(self, effect: str, key: str, phase: str, pid: int) -> None:
        if (phase not in {"pre_downstream_kill9", "post_downstream_pre_ack_kill9"}
                or type(pid) is not int or pid <= 1 or pid == os.getpid()):
            raise ValueError("invalid gateway kill hook")
        with self._lock:
            self._kills[effect, key] = phase, pid

    def _kill_candidate(self, pid: int) -> None:
        if self._signal_candidate is None:
            os.kill(pid, signal.SIGKILL)
        else:
            self._signal_candidate(pid)

    def stats(self, effect: str, key: str) -> EffectStats:
        with self._lock:
            record = self._ledger.get((effect, key))
            return record.snapshot() if record is not None else EffectStats()

    def snapshot(self) -> dict[tuple[str, str], EffectStats]:
        with self._lock:
            return {key: value.snapshot() for key, value in self._ledger.items()}

    @property
    def raw_calls(self) -> int:
        with self._lock:
            return sum(record.raw_calls for record in self._ledger.values())

    @property
    def committed_effects(self) -> int:
        with self._lock:
            return sum(record.response is not None for record in self._ledger.values())

    def _handle(self, effect: str, payload: dict) -> tuple[int, dict] | None:
        key = payload["idempotency_key"]
        slot = effect, key
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = hashlib.sha256(encoded.encode("ascii")).hexdigest()
        with self._lock:
            record = self._ledger.setdefault(slot, _Effect(digest, payload))
            record.raw_calls += 1
            if record.payload_hash != digest:
                return 409, {"error": "idempotency key payload conflict"}
            hook = self._kills.get(slot)
            if hook and hook[0] == "pre_downstream_kill9":
                del self._kills[slot]
                self._kill_candidate(hook[1])
                return None
            delay = next((rule for rule in self._delays if rule.effect == effect
                          and (rule.key is None or rule.key == key)
                          and all(k in payload and payload[k] == v for k, v in rule.target.items())), None)
            if delay:
                self._delays.remove(delay)
                delay.window.delay_start_ts = time.monotonic()
                delay.window.entered.set()
            fault = self._failures.get(slot)
            if fault:
                fault.remaining -= 1
                if not fault.remaining:
                    del self._failures[slot]

        if delay:
            self._stop.wait(delay.seconds)
            delay.window.delay_end_ts = time.monotonic()
            delay.window.finished.set()
        if self._stop.is_set():
            return None
        if fault:
            if fault.mode == "500":
                return 500, {"error": "injected upstream failure"}
            if fault.mode == "timeout":
                self._stop.wait(fault.timeout_seconds)
            return None

        with self._lock:
            if record.response is None:
                record.response = {f"{effect}_id": f"{effect}_{digest[:24]}"}
                hook = self._kills.get(slot)
                if hook and hook[0] == "post_downstream_pre_ack_kill9":
                    del self._kills[slot]
                    self._kill_candidate(hook[1])
                    return None
            return 200, record.response

    def __enter__(self) -> HttpDownstreamProxy:
        if self._thread is not None or self._stop.is_set():
            raise RuntimeError("gateway contexts are single use")
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def _reply(self, status: int, data: dict) -> None:
                wire = json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(wire)))
                self.end_headers()
                self.wfile.write(wire)

            def do_POST(self):
                self.close_connection = True
                try:
                    effect = self.path.removeprefix("/")
                    if effect not in proxy._effects:
                        self._reply(404, {"error": "unknown effect"})
                        return
                    try:
                        length = int(self.headers.get("Content-Length", "0"))
                        if not 0 < length <= 65_536:
                            raise ValueError("invalid body length")
                        payload = parse_json_str(self.rfile.read(length).decode("utf-8"))
                        key = payload.get("idempotency_key")
                        if not isinstance(key, str) or not key:
                            raise ValueError("missing idempotency key")
                        result = proxy._handle(effect, payload)
                    except (ValueError, RecursionError, IRValidationError):
                        self._reply(400, {"error": "invalid effect payload"})
                        return
                    if result is not None:
                        self._reply(*result)
                except OSError:
                    # A dropped connection (including the peer dying mid-response)
                    # must not become a second effect or a noisy server traceback.
                    pass

        self._server = _GatewayServer(("127.0.0.1", 0), Handler)
        server = self._server
        self._thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02},
            name="slb-http-downstream", daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        if self._server is not None and self._thread is not None:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join()
            self._server = None
