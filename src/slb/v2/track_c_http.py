"""Track C v2: export and grade an HTTP/SQLite service locally or in Docker."""

from __future__ import annotations

import http.client
import json
import math
import shutil
import stat
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from slb.core import IRValidationError, parse_json_str
from slb.sandbox import (
    SandboxConfig,
    SandboxError,
    build_docker_client_env,
    build_docker_run_command,
    check_docker_available,
    cleanup_docker_container,
    generate_container_name,
    resolve_docker_staging_root,
)
from slb.scoring import parse_strict_iso_date
from slb.v2 import _http_loopback_relay
from slb.v2._http_loopback_relay import LoopbackRelay
from slb.v2.http_downstream_proxy import HttpDownstreamProxy

_PROFILES = ("functional", "concurrent", "crash_recovery")
_MAX_RESPONSE_BYTES = 1024 * 1024


def _wall_budget(value: float) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0):
        raise ValueError("max_wall_seconds must be a finite positive number")
    return float(value)


@dataclass(frozen=True)
class HttpServiceTaskBundle:
    task_dir: Path
    task_format: str
    track: str
    task_id: str
    origin_date: str
    family: str
    tier: int
    quadrant: str
    http_service_spec: str
    required_profiles: tuple[str, ...]
    max_wall_seconds: float
    private_anchor: bool

    @classmethod
    def load(cls, task_dir: Path) -> HttpServiceTaskBundle:
        root = Path(task_dir)
        if not root.is_dir() or root.is_symlink():
            raise ValueError(f"expected a task directory, got {root}")
        root = root.resolve()
        meta = parse_json_str(_bundle_file(root, "task.json").read_text(encoding="utf-8"))

        def text(field: str) -> str:
            value = meta.get(field)
            if not isinstance(value, str) or not value or value.strip() != value:
                raise ValueError(f"task field {field!r} must be a canonical nonempty string")
            return value

        if meta.get("task_format") != "v2_http_sqlite" or meta.get("track") != "C":
            raise ValueError("expected task_format=v2_http_sqlite and track=C")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", text("task_id")):
            raise ValueError("invalid task_id")
        parse_strict_iso_date(text("origin_date"), "task origin_date")
        if meta.get("required_profiles") != list(_PROFILES):
            raise ValueError(f"required_profiles must be {list(_PROFILES)!r}")
        if type(meta.get("tier")) is not int or meta["tier"] not in {1, 2, 3}:
            raise ValueError("tier must be 1, 2 or 3")
        if not isinstance(meta.get("private_anchor"), bool):
            raise ValueError("private_anchor must be a boolean")
        return cls(
            root, meta["task_format"], meta["track"], text("task_id"), text("origin_date"),
            text("family"), meta["tier"], text("quadrant"), text("http_service_spec"),
            _PROFILES, _wall_budget(meta.get("max_wall_seconds")), meta["private_anchor"],
        )

    def public_metadata(self) -> dict:
        # Explicit allowlist: never expose plugin selection, private anchors,
        # grading budgets, or arbitrary metadata added to the source task.json.
        spec_file = "intent.md" if (self.task_dir / "intent.md").is_file() else "design_spec.md"
        meta = {
            "task_format": self.task_format,
            "track": self.track,
            "task_id": self.task_id,
            "origin_date": self.origin_date,
            "family": self.family,
            "tier": self.tier,
            "quadrant": self.quadrant,
            "required_profiles": list(self.required_profiles),
        }
        if spec_file != "design_spec.md":
            meta["spec_file"] = spec_file
        return meta


def _bundle_file(root: Path, relative: str) -> Path:
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f"refusing symlink in task bundle: {relative}")
    if not path.is_file():
        raise ValueError(f"missing task file: {relative}")
    return path


def export_http_service_task(task_dir: Path, out_dir: Path, *, allow_private_anchor: bool = False) -> dict:
    """Export the three public files into a new or empty directory."""
    task = HttpServiceTaskBundle.load(task_dir)
    if task.private_anchor and not allow_private_anchor:
        raise ValueError("cannot export a private anchor")
    out = Path(out_dir)
    if out.resolve().is_relative_to(task.task_dir):
        raise ValueError("export directory must be outside the task bundle")
    public = task.public_metadata()
    spec_file = public.get("spec_file", "design_spec.md")
    files = {
        spec_file: _bundle_file(task.task_dir, spec_file).read_bytes(),
        "server.py": _bundle_file(task.task_dir, "starter/server.py").read_bytes(),
        "task_public.json": (json.dumps(public, indent=2, sort_keys=True) + "\n").encode(),
    }
    if out.is_symlink():
        raise ValueError("refusing a symlink export directory")
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ValueError("export directory must be empty")
    for name, content in files.items():
        with (out / name).open("xb") as dest:
            dest.write(content)
    return public


class CandidateHTTPError(RuntimeError):
    """The candidate failed to provide a usable HTTP response."""


class _DeadlineExceeded(TimeoutError):
    pass


class HttpServiceContext:
    """Lifecycle, real HTTP client, and observations shared by verification plugins."""

    def __init__(
        self, candidate: Path, workdir: Path, proxy: HttpDownstreamProxy, deadline: float,
    ) -> None:
        self.candidate = Path(candidate).resolve()
        self.workdir = Path(workdir).resolve()
        self.db_path = self.workdir / "service.sqlite3"
        self.proxy = proxy
        self.deadline = deadline
        self.details: dict = {}
        self.checkpoints: list[str] = []
        self._process: subprocess.Popen | None = None
        self._port = 0
        self._peak = 0
        self._peak_lock = threading.Lock()
        self._process_lock = threading.Lock()
        self._stop = threading.Event()
        self._monitor = threading.Thread(target=self._observe, name="slb-http-observer", daemon=True)

    @property
    def pid(self) -> int:
        if self._process is None:
            raise RuntimeError("candidate process is not running")
        return self._process.pid

    def _sample_disk(self) -> None:
        size = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                size += self.db_path.with_name(self.db_path.name + suffix).stat().st_size
            except FileNotFoundError:
                pass
        with self._peak_lock:
            self._peak = max(self._peak, size)

    @property
    def peak_sqlite_bytes(self) -> int:
        self._sample_disk()
        with self._peak_lock:
            return self._peak

    def _observe(self) -> None:
        while not self._stop.is_set():
            self._sample_disk()
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                # Enforce the wall limit even if a peer dribbles HTTP bytes often
                # enough to prevent a socket idle timeout.
                with self._process_lock:
                    self._signal_group()
                return
            self._stop.wait(min(0.005, remaining))

    def _remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _DeadlineExceeded("HTTP service verification exceeded its wall-clock budget")
        return remaining

    def checkpoint(self, name: str) -> None:
        self._remaining()
        if name not in self.checkpoints:
            self.checkpoints.append(name)

    def request(
        self, method: str, path: str, body: dict | None = None,
        *, headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        return self._request(method, path, body, headers, socket_timeout=2.0)

    def http_connection(self, *, timeout: float = 2.0) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self._port, timeout=min(timeout, self._remaining()))

    def _request(self, method, path, body, headers, *, socket_timeout) -> tuple[int, dict]:
        self._sample_disk()
        conn = self.http_connection(timeout=socket_timeout)
        try:
            wire = None if body is None else json.dumps(body, allow_nan=False).encode("utf-8")
            req_headers = {"Accept": "application/json"}
            if wire is not None:
                req_headers["Content-Type"] = "application/json"
            req_headers.update(headers or {})
            conn.request(method, path, body=wire, headers=req_headers)
            response = conn.getresponse()
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                raise CandidateHTTPError(f"{method} {path}: response body too large")
            return response.status, parse_json_str(raw.decode("utf-8"))
        except (OSError, http.client.HTTPException, UnicodeError, IRValidationError) as exc:
            self._remaining()
            raise CandidateHTTPError(f"{method} {path}: {type(exc).__name__}: {exc}") from exc
        finally:
            conn.close()
            self._sample_disk()

    def _signal_group(self) -> None:
        if self._process is not None:
            try:
                os.killpg(self._process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def kill(self) -> None:
        """Abruptly stop the candidate and confirm that it actually died by SIGKILL."""
        self._sample_disk()
        with self._process_lock:
            self._signal_group()
        self.wait_killed()

    def wait_killed(self) -> None:
        """Reap a candidate killed by a gateway hook without sending the signal ourselves."""
        proc = self._process
        if proc is None:
            raise RuntimeError("no candidate process to reap")
        try:
            status = proc.wait(timeout=min(8, self._remaining()))
        except subprocess.TimeoutExpired as exc:
            self._remaining()
            raise AssertionError("candidate did not die at the SIGKILL boundary") from exc
        self._remaining()
        if status != -signal.SIGKILL:
            raise AssertionError(f"candidate should exit from SIGKILL, got status {status}")
        self._sample_disk()

    def _cleanup_candidate(self) -> None:
        with self._process_lock:
            if self._process is not None:
                # Kill by group even if the leader already exited; workers may remain.
                self._signal_group()
                self._process.wait(timeout=8)
                self._process = None

    def restart(self) -> None:
        self._cleanup_candidate()
        with self._process_lock:
            self._remaining()
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", 0))
                self._port = probe.getsockname()[1]
            env = os.environ.copy()
            env.pop("PYTHONPATH", None)
            self._process = subprocess.Popen(
                [sys.executable, "-B", str(self.candidate), "--host", "127.0.0.1",
                 "--port", str(self._port), "--db", str(self.db_path), "--downstream-url", self.proxy.url],
                cwd=self.workdir, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
        self._wait_ready()

    def _wait_ready(self) -> None:
        assert self._process is not None
        while True:
            self._remaining()
            code = self._process.poll()
            if code is not None:
                raise CandidateHTTPError(f"candidate exited with status {code} before /health became ready")
            conn = self.http_connection(timeout=0.2)
            try:
                conn.request("GET", "/health")
                if conn.getresponse().status == 200:
                    return
            except (OSError, http.client.HTTPException):
                pass
            finally:
                conn.close()
            time.sleep(min(0.02, self._remaining()))

    def require_sqlite(self) -> None:
        message = "the supplied --db path does not contain a readable SQLite database"
        if not self.db_path.is_file():
            raise AssertionError(message)
        try:
            with self.db_path.open("rb") as stream:
                if stream.read(16) != b"SQLite format 3\x00":
                    raise AssertionError(message)
            with closing(sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True,
                                         timeout=min(0.2, self._remaining()))) as db:
                db.execute("PRAGMA schema_version").fetchone()
        except (OSError, sqlite3.Error) as exc:
            raise AssertionError(message) from exc

    def sqlite_contents(self) -> tuple[str, ...]:
        """Committed SQLite state, without an assumption about table layout."""
        self.require_sqlite()
        with closing(sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True)) as db:
            return tuple(db.iterdump())

    def __enter__(self) -> HttpServiceContext:
        self._monitor.start()
        try:
            self.restart()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        try:
            self._cleanup_candidate()
        finally:
            self._monitor.join()


class _DockerHTTPConnection(http.client.HTTPConnection):
    def __init__(self, relay: LoopbackRelay, timeout: float) -> None:
        super().__init__("127.0.0.1", _http_loopback_relay._CANDIDATE_PORT, timeout=timeout)
        self._relay = relay

    def connect(self) -> None:
        client, relay_socket = socket.socketpair()
        client.settimeout(self.timeout)
        relay_socket.settimeout(4)
        try:
            self._relay.open(relay_socket)
        except BaseException:
            client.close()
            raise
        self.sock = client


# Only inspect application-owned SQLite within the same resource limits as the
# service. No grading code, expectations, or plaintext credentials go here.
_SQLITE_PROBE = r"""
import json, os, sqlite3, stat, sys
sys.path.insert(0, '/candidate-relay')
from relay import protect_stdio
protect_stdio()
path = '/state/service.sqlite3'
try:
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise ValueError('not a regular SQLite file')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as db:
        if db.read(16) != b'SQLite format 3\0':
            raise ValueError('not a SQLite file')
    db = sqlite3.connect('file:' + path + '?mode=ro', uri=True, timeout=0.2)
    db.execute('PRAGMA schema_version').fetchone()
    if sys.argv[1] == 'dump':
        remaining = 4 * 1024 * 1024
        for line in db.iterdump():
            wire = json.dumps(line).encode('ascii') + b'\n'
            remaining -= len(wire)
            if remaining < 0:
                raise ValueError('SQLite dump too large')
            sys.stdout.buffer.write(wire)
except (OSError, ValueError, sqlite3.Error):
    sys.exit(3)
"""


class _DockerHttpServiceContext(HttpServiceContext):
    """Keep the verifier and gateway ledger host-side across container crashes."""

    def __init__(self, candidate, staging, proxy, deadline, sandbox) -> None:
        state = staging / "state"
        state.mkdir()
        state.chmod(0o1777)
        super().__init__(candidate, state, proxy, deadline)
        self.sandbox = sandbox
        self._env = build_docker_client_env()
        self._name: str | None = None
        self._relay: LoopbackRelay | None = None
        self._receiver: threading.Thread | None = None
        self._kill_error: Exception | None = None
        self._kill_delivered = False
        self._ready = threading.Event()
        self.executed = False
        self._artifact = staging / f"server{candidate.suffix.lower()}"
        shutil.copyfile(candidate, self._artifact)
        self._artifact.chmod(0o444)
        self._relay_dir = staging / "relay"
        self._relay_dir.mkdir(mode=0o755)
        relay_file = self._relay_dir / "relay.py"
        shutil.copyfile(Path(_http_loopback_relay.__file__), relay_file)
        relay_file.chmod(0o444)

    def _sample_disk(self) -> None:
        # The sandbox can write any directory entry below /state. Never follow
        # its links or open any of its database files on the grader host.
        size = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                info = self.db_path.with_name(self.db_path.name + suffix).lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                size += info.st_size
        with self._peak_lock:
            self._peak = max(self._peak, size)

    def _docker(self, *args, timeout=5.0) -> subprocess.CompletedProcess:
        return subprocess.run([self.sandbox.docker_bin, *args], env=self._env,
                              capture_output=True, timeout=timeout)

    def http_connection(self, *, timeout: float = 2.0) -> http.client.HTTPConnection:
        if self._relay is None:
            raise RuntimeError("HTTP relay is not running")
        return _DockerHTTPConnection(self._relay, min(timeout, self._remaining()))

    def _signal_group(self) -> None:
        if self._name is None or self._process is None or self._process.poll() is not None:
            return
        try:
            res = self._docker("kill", "--signal=KILL", self._name)
            if res.returncode == 0:
                self._kill_delivered = True
            elif self._process.poll() is None:
                raise SandboxError(f"Docker could not deliver SIGKILL: {res.stderr[:1024]!r}")
        except (OSError, SandboxError, subprocess.TimeoutExpired) as exc:
            self._kill_error = exc

    def signal_candidate(self, token: int) -> None:
        # This token is the attached client's host PID, not a Linux PID to kill.
        # Guard against a stale hook referencing a previous service generation.
        with self._process_lock:
            if self._process is not None and self._process.pid == token:
                self._signal_group()

    def wait_killed(self) -> None:
        # The closed client connection may be observed before the Docker CLI
        # handling the gateway hook has acknowledged delivery of SIGKILL.
        proc = self._process
        if proc is None:
            raise RuntimeError("no Docker candidate to reap")
        try:
            status = proc.wait(timeout=min(8, self._remaining()))
        except subprocess.TimeoutExpired as exc:
            if self._kill_error is not None:
                raise SandboxError(f"Docker crash signal failed: {self._kill_error}") from exc
            self._remaining()
            raise AssertionError("candidate did not die at the SIGKILL boundary") from exc
        with self._process_lock:
            if self._kill_error is not None:
                raise SandboxError(f"Docker crash signal failed: {self._kill_error}")
            delivered = self._kill_delivered
        self._remaining()
        if not delivered or status != 128 + signal.SIGKILL:
            raise AssertionError(f"Docker candidate should exit from a verified SIGKILL, got status {status}")
        self._sample_disk()

    def _observe(self) -> None:
        while not self._stop.is_set():
            self._sample_disk()
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                with self._process_lock:
                    if self._relay is not None:
                        self._relay.close()  # interrupt continuously streaming peers
                    self._signal_group()
                return
            self._stop.wait(min(0.005, remaining))

    def _cleanup_candidate(self) -> None:
        with self._process_lock:
            relay, proc, name = self._relay, self._process, self._name
            receiver = self._receiver
            self._relay = self._process = self._name = self._receiver = None
            if relay is not None:
                relay.close()
            if proc is not None:
                try:
                    if proc.poll() is None:
                        # Give the daemon its normal signal/removal path first.
                        with suppress(OSError, subprocess.TimeoutExpired):
                            self._docker("kill", "--signal=KILL", name, timeout=2)
                        try:
                            proc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=2)
                    if name is not None and not cleanup_docker_container(self.sandbox, name):
                        residual = self._docker("ps", "-aq", "--filter", f"name=^/{name}$", timeout=2)
                        if residual.returncode != 0 or residual.stdout.strip():
                            raise SandboxError(f"failed to remove Docker HTTP container {name}")
                finally:
                    if receiver is not None:
                        receiver.join(timeout=2)
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        if pipe is not None:
                            with suppress(OSError):
                                pipe.close()

    def _receive(self, relay: LoopbackRelay) -> None:
        try:
            if relay.reader.read(len(_http_loopback_relay._READY)) == _http_loopback_relay._READY:
                self.executed = True
                self._ready.set()
                relay.run()
        finally:
            relay.close()

    def restart(self) -> None:
        self._cleanup_candidate()
        gateway = urlsplit(self.proxy.url)
        if gateway.scheme != "http" or gateway.hostname != "127.0.0.1" or gateway.port is None:
            raise SandboxError("Docker HTTP gateway must use a fixed loopback HTTP fixture")
        with self._process_lock:
            self._remaining()
            name = generate_container_name("slb-http")
            cmd = list(build_docker_run_command(
                self.sandbox, ("-I", "-B", "/candidate-relay/relay.py", self._artifact.name),
                mounts=((self._artifact, f"/candidate/{self._artifact.name}", True),
                        (self._relay_dir, "/candidate-relay", True),
                        (self.workdir, "/state", False)),
                workdir="/state",
                env={"HOME": "/tmp", "TMPDIR": "/tmp", "PYTHONPATH": ""},
                interactive_stdio=True, container_name=name,
                tmpfs_exec=self._artifact.suffix in {".go", ".rs"},
            ))
            # The supervisor protects its stdio before spawning the candidate.
            # A separate, same-UID tini would retain unprotected copies of the
            # attached file descriptors (reachable as /proc/1/fd/*).
            cmd.remove("--init")
            # Own removal so simultaneous daemon auto-removal cannot race rm.
            cmd.remove("--rm")
            cmd[2:2] = ["--init=false", "--entrypoint=python3", "--log-driver=none"]
            self._ready.clear()
            self._kill_error = None
            self._kill_delivered = False
            self._name = name
            proc = self._process = subprocess.Popen(
                cmd, env=self._env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True,
            )
            relay = self._relay = LoopbackRelay(proc.stdout, proc.stdin, host=True, target_port=gateway.port)
            self._receiver = threading.Thread(target=self._receive, args=(relay,), daemon=True)
            self._receiver.start()
        while not self._ready.wait(min(0.02, self._remaining())):
            if proc.poll() is not None:
                detail = proc.stderr.read(1024).decode("utf-8", errors="replace").strip()
                raise SandboxError(f"Docker HTTP launch failed (status {proc.returncode}): {detail}")
        self._wait_ready()

    def _sqlite_probe(self, mode: str) -> bytes:
        try:
            result = self._docker("exec", self._name, "python3", "-I", "-B", "-c", _SQLITE_PROBE, mode,
                                  timeout=min(5, self._remaining()))
        except subprocess.TimeoutExpired as exc:
            self._remaining()
            raise CandidateHTTPError("candidate SQLite observation timed out") from exc
        if result.returncode == 3:
            raise AssertionError("the supplied --db path does not contain a readable SQLite database")
        if result.returncode != 0:
            raise SandboxError(f"Docker SQLite observation failed (status {result.returncode})")
        return result.stdout

    def require_sqlite(self) -> None:
        self._sqlite_probe("check")

    def sqlite_contents(self) -> tuple[str, ...]:
        return tuple(json.loads(line) for line in self._sqlite_probe("dump").splitlines())


def grade_http_service_task(
    task_dir: Path, candidate_path: Path, *, profile: str = "functional",
    max_wall_seconds: float | None = None, sandbox: SandboxConfig | None = None,
) -> dict:
    """Run one HTTP profile, preserving SQLite and downstream state across restarts."""
    # Defer discovery: plugins can import the context and HTTP error from this module.
    from slb.http_services import get_http_service
    from slb.snapshot import compute_submission_sha256, compute_task_content_sha256

    task = HttpServiceTaskBundle.load(task_dir)
    if profile not in task.required_profiles:
        raise ValueError(f"unknown HTTP service profile: {profile!r}")
    timeout = task.max_wall_seconds if max_wall_seconds is None else _wall_budget(max_wall_seconds)
    spec = get_http_service(task.http_service_spec)
    sandbox = sandbox or SandboxConfig()
    candidate = Path(candidate_path)
    candidate_is_symlink = candidate.is_symlink()
    if candidate.is_dir():
        candidate = candidate / "server.py"
        candidate_is_symlink |= candidate.is_symlink()
    candidate = candidate.resolve()
    start = time.monotonic()
    report = {
        "task_id": task.task_id, "track": task.track, "task_format": task.task_format,
        "origin_date": task.origin_date, "family": task.family, "tier": task.tier,
        "quadrant": task.quadrant, "content_sha256": compute_task_content_sha256(task.task_dir),
        # The shared scorer still calls the sequential Track C profile "sequential".
        "profile": "sequential" if profile == "functional" else profile,
        "http_profile": profile, "verifier_revision": 1,
        "coverage": [], "verdict": "PASS", "termination_reason": "COMPLETED",
        "official_eligible": False, "isolation_mode": sandbox.isolation_mode,
        "policy_overridden": timeout != task.max_wall_seconds,
    }
    if not candidate.is_file() or (sandbox.mode == "docker" and candidate_is_symlink):
        return dict(report, verdict="INVALID", score=0, error="candidate must be a regular file",
                    wall_seconds=time.monotonic() - start)
    if sandbox.mode == "docker" and candidate.suffix.lower() not in _http_loopback_relay.RUNTIME_SUFFIXES:
        return dict(report, verdict="INVALID", score=0, error="unsupported Docker HTTP candidate extension",
                    wall_seconds=time.monotonic() - start)

    ctx: HttpServiceContext | None = None
    proxy: HttpDownstreamProxy | None = None
    try:
        report["submission_sha256"] = compute_submission_sha256(candidate)
        with ExitStack() as resources:
            if sandbox.mode == "docker":
                if not sandbox.is_official_isolation:
                    raise SandboxError("Docker HTTP grading requires hardened networkless isolation")
                ok, detail = check_docker_available(sandbox, timeout_seconds=min(5, timeout))
                if not ok:
                    raise SandboxError(detail)
                workdir = resources.enter_context(tempfile.TemporaryDirectory(
                    prefix="slb-http-", dir=resolve_docker_staging_root(sandbox),
                ))

                def signal_candidate(token: int) -> None:
                    assert isinstance(ctx, _DockerHttpServiceContext)
                    ctx.signal_candidate(token)

                proxy = resources.enter_context(HttpDownstreamProxy(signal_candidate=signal_candidate))
                ctx = _DockerHttpServiceContext(candidate, Path(workdir), proxy, start + timeout, sandbox)
            else:
                workdir = resources.enter_context(tempfile.TemporaryDirectory(prefix="slb-http-"))
                proxy = resources.enter_context(HttpDownstreamProxy())
                ctx = HttpServiceContext(candidate, Path(workdir), proxy, start + timeout)
            with ctx:
                getattr(spec, profile)(ctx)
                ctx.require_sqlite()
                ctx._remaining()
            if compute_submission_sha256(candidate) != report["submission_sha256"]:
                raise ValueError("Track C submission changed while grading")
    except _DeadlineExceeded as exc:
        if isinstance(ctx, _DockerHttpServiceContext) and not ctx.executed:
            report.update(verdict="INCONCLUSIVE", termination_reason="INFRA_ERROR",
                          error="Docker HTTP relay did not start within the wall-clock budget")
        else:
            report.update(verdict="FAIL", termination_reason="CANDIDATE_DEADLINE_VIOLATION", error=str(exc))
    except (CandidateHTTPError, AssertionError) as exc:
        report.update(verdict="FAIL", termination_reason="COUNTEREXAMPLE_FOUND", error=str(exc))
    except Exception as exc:
        report.update(verdict="INCONCLUSIVE", termination_reason="INFRA_ERROR",
                      error=f"{type(exc).__name__}: {exc}")

    if ctx is not None and proxy is not None:
        report["details"] = {
            **ctx.details, "checkpoints": list(ctx.checkpoints),
            "peak_sqlite_bytes": ctx.peak_sqlite_bytes,
            "downstream_raw_calls": proxy.raw_calls,
            "downstream_committed_effects": proxy.committed_effects,
        }
        if profile == "crash_recovery":
            passed = len(set(ctx.checkpoints) & set(spec.crash_scenarios))
            required = len(spec.crash_scenarios)
            report["coverage"] = [f"CRASH_RECOVERY({passed}/{required})"]
            if report["verdict"] == "PASS" and passed != required:
                report.update(verdict="INCONCLUSIVE", termination_reason="INFRA_ERROR",
                              error="crash profile omitted a required scenario checkpoint")
        elif report["verdict"] == "PASS":
            count = max(1, len(ctx.checkpoints))
            token = (f"CONCURRENT_SAMPLED({count},max_in_flight={spec.max_in_flight})"
                     if profile == "concurrent" else f"SAMPLED({count})")
            report["coverage"] = [token]

    report["official_eligible"] = (
        sandbox.is_official_isolation and not report["policy_overridden"]
        and isinstance(ctx, _DockerHttpServiceContext) and ctx.executed
        and report["termination_reason"] != "INFRA_ERROR"
    )
    report["score"] = int(report["verdict"] == "PASS")
    report["wall_seconds"] = time.monotonic() - start
    return report
