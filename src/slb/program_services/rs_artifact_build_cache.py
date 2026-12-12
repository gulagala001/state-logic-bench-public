"""Track C: black-box build-cache certification across local and upstream processes.

The verifier uses only the cache's public CLI/HTTP surface, upstream observations,
and volume-level space/bit-rot probes. No candidate files or internal lock paths
are assumed. The upstream runs outside all contestant process groups.
"""

from __future__ import annotations

import hashlib
import http.client
import os
import select
import signal
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from slb.program_services import register_program_service
from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext

DIGEST = "X-Artifact-Sha256"
MIB = 1024 * 1024
_IO_SECONDS = 7.0


def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _data(label: str, size: int) -> bytes:
    return hashlib.shake_256(label.encode()).digest(size)


@dataclass(frozen=True)
class Artifact:
    key: str
    body: bytes
    digest: str = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "digest", _sha(self.body))


@dataclass
class Gate:
    phase: str
    arrived: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    # A before-body gate records exactly how many bytes crossed the boundary.
    received: int = 0


@dataclass(frozen=True)
class Upload:
    key: str
    result: str
    received: int


class Upstream:
    """Immutable archives and an event journal, with one-shot TCP fault gates."""

    def __init__(self):
        self.lock = threading.Lock()
        self._archives: dict[str, Artifact] = {}
        self._calls: list[tuple[str, str]] = []
        self._uploads: list[Upload] = []
        self._gates: dict[tuple[str, str, str], Gate] = {}
        self._corrupt: set[str] = set()
        self._outage = False
        remote = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                self.connection.settimeout(15)

            def log_message(self, *_args):
                pass

            def _send(self, code, body=b"", digest=None):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                if digest is not None:
                    self.send_header(DIGEST, digest)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _key(self):
                prefix = "/cache/"
                if not self.path.startswith(prefix) or not self.path[len(prefix):]:
                    self._send(404)
                    return None
                key = self.path[len(prefix):]
                with remote.lock:
                    remote._calls.append((self.command, key))
                return key

            def do_GET(self):
                self.close_connection = True
                key = self._key()
                if key is None:
                    return
                gate = remote._take_gate(self.command, key, "before-response")
                try:
                    remote._hold(gate)
                    with remote.lock:
                        artifact = remote._archives.get(key)
                        corrupt = key in remote._corrupt
                    if artifact is None:
                        self._send(404)
                    else:
                        body = artifact.body
                        if corrupt and body:
                            body = bytes([body[0] ^ 1]) + body[1:]
                        self._send(200, body, artifact.digest)
                except OSError:
                    pass  # Client disconnected while this upstream was gated.
                finally:
                    if gate:
                        gate.finished.set()

            do_HEAD = do_GET

            def do_PUT(self):
                self.close_connection = True
                key = self._key()
                if key is None:
                    return
                try:
                    size = int(self.headers["Content-Length"])
                    if not 0 <= size <= 64 * MIB:
                        raise ValueError
                except (TypeError, ValueError):
                    self._send(400)
                    return
                with remote.lock:
                    unavailable = remote._outage
                before = remote._take_gate("PUT", key, "before-body")
                received = 0
                chunks = []
                try:
                    remote._hold(before)
                    while received < size:
                        chunk = self.rfile.read1(min(size - received, 64 * 1024))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        received += len(chunk)
                    if received != size:
                        remote._record(key, "interrupted", received)
                        return
                except OSError:
                    remote._record(key, "interrupted", received)
                    return
                finally:
                    if before:
                        before.received = received
                        before.finished.set()

                body = b"".join(chunks)
                artifact = Artifact(key, body)
                with remote.lock:
                    old = remote._archives.get(key)
                    if artifact.digest != self.headers.get(DIGEST):
                        status, result = 422, "damaged"
                    elif unavailable:
                        status, result = 503, "unavailable"
                    elif old is None:
                        remote._archives[key] = artifact
                        status, result = 201, "committed"
                    elif old == artifact:
                        status, result = 200, "duplicate"
                    else:
                        status, result = 409, "conflict"
                    remote._uploads.append(Upload(key, result, received))

                after = (remote._take_gate("PUT", key, "after-commit")
                         if result == "committed" else None)
                try:
                    if after:
                        remote._hold(after)
                        # The archive transaction committed; close without a single
                        # response byte. HEAD can resolve this ambiguity.
                        return
                    self._send(status, digest=artifact.digest if status < 300 else None)
                except OSError:
                    pass
                finally:
                    if after:
                        after.finished.set()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # Small advertised receive window while an upload is stalled before read.
        self.server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        self.thread.start()
        self.address = f"127.0.0.1:{self.server.server_port}"

    def close(self):
        with self.lock:
            for gate in self._gates.values():
                gate.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def plan(self, method: str, key: str, phase: str) -> Gate:
        token = (method, key, phase)
        gate = Gate(phase)
        with self.lock:
            if token in self._gates:
                raise ValueError(f"upstream fault already planned: {token}")
            self._gates[token] = gate
        return gate

    def _take_gate(self, method, key, phase):
        with self.lock:
            gate = self._gates.get((method, key, phase))
            if gate and not gate.arrived.is_set():
                gate.arrived.set()
                return gate
        return None

    @staticmethod
    def _hold(gate):
        if gate:
            gate.release.wait(20)

    def _record(self, key, result, received):
        with self.lock:
            self._uploads.append(Upload(key, result, received))

    def seed(self, artifact: Artifact):
        with self.lock:
            self._archives[artifact.key] = artifact

    def corrupt(self, key: str, enabled: bool):
        with self.lock:
            if enabled:
                self._corrupt.add(key)
            else:
                self._corrupt.discard(key)

    def outage(self, enabled: bool):
        with self.lock:
            self._outage = enabled

    def archive(self, key: str) -> Artifact | None:
        with self.lock:
            return self._archives.get(key)

    def calls(self, method: str, key: str) -> int:
        with self.lock:
            return self._calls.count((method, key))

    def uploads(self, key: str) -> list[Upload]:
        with self.lock:
            return [entry for entry in self._uploads if entry.key == key]


@dataclass(frozen=True)
class Reply:
    status: int
    body: bytes
    digest: str | None


class Cache:
    def __init__(self, ctx: ProgramServiceContext, label: str):
        self.ctx = ctx
        self.label = label
        self.root = ctx.workdir / label
        self.root.mkdir()
        self.bin = ctx.build_rust_binary()
        self.procs: dict[subprocess.Popen, str] = {}
        self.remote = Upstream()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        for proc in self.procs:
            self.ctx.sigkill(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
        self.remote.close()

    def argv(self, *args):
        return [str(self.bin), "--root", str(self.root), *map(str, args)]

    def spawn(self, name, *args):
        proc = self.ctx.spawn(self.argv(*args))
        self.procs[proc] = name
        return proc

    def serve(self, name="daemon"):
        proc = self.spawn(name, "serve", "--listen", "127.0.0.1:0", "--remote", f"http://{self.remote.address}")
        lines = self.lines(proc, "LISTEN ", "daemon did not announce its bound address")
        address = lines[-1].removeprefix("LISTEN ")
        assert len(lines) == 1 and address.startswith("127.0.0.1:"), f"invalid daemon announcement: {lines}"
        try:
            port = int(address.rsplit(":", 1)[1])
            assert 0 < port <= 65535
        except (ValueError, AssertionError) as exc:
            raise CandidateProgramError(f"invalid daemon listen address: {address}") from exc
        assert self.request(address, "GET", "/health").status == 200, "daemon health check failed"
        return proc, address

    def lines(self, proc, prefix, message):
        # Spawn returns a buffered text pipe; read at the FD instead so selector
        # and text read-ahead cannot disagree about whether a line is available.
        fd = proc.stdout.fileno()
        end = time.monotonic() + min(self.ctx.remaining(), _IO_SECONDS)
        lines = []
        partial = b""
        while time.monotonic() < end:
            ready, _, _ = select.select([fd], [], [], max(0, end - time.monotonic()))
            if not ready:
                break
            chunk = os.read(fd, 4096)
            if not chunk:
                err_fd = proc.stderr.fileno()
                stderr = (os.read(err_fd, 1024).decode("utf-8", errors="replace")
                          if select.select([err_fd], [], [], 0)[0] else "")
                raise CandidateProgramError(f"{message}: closed output ({proc.poll()}): {stderr}")
            partial += chunk
            while b"\n" in partial:
                line, partial = partial.split(b"\n", 1)
                lines.append(line.decode("utf-8", errors="replace"))
                if lines[-1].startswith(prefix):
                    return lines
            assert sum(map(len, lines)) + len(partial) < 256 * 1024, f"{message}: excessive output"
        self.ctx.remaining()
        raise CandidateProgramError(message)

    def request(self, address, method, path, *, body=None, digest=None, message=None):
        timeout = min(self.ctx.remaining(), _IO_SECONDS)
        con = http.client.HTTPConnection(address, timeout=timeout)
        try:
            headers = {"Connection": "close"}
            if digest is not None:
                headers[DIGEST] = digest
            con.request(method, path, body=body, headers=headers)
            reply = con.getresponse()
            return Reply(reply.status, reply.read(), reply.getheader(DIGEST))
        except (OSError, http.client.HTTPException, ValueError) as exc:
            self.ctx.remaining()
            raise CandidateProgramError(message or f"{method} {path} did not complete: {type(exc).__name__}") from exc
        finally:
            con.close()

    def put(self, address, artifact, *, digest=None, message=None):
        return self.request(address, "PUT", f"/cache/{artifact.key}", body=artifact.body,
                            digest=artifact.digest if digest is None else digest, message=message)

    def get(self, address, artifact):
        return self.request(address, "GET", f"/cache/{artifact.key}")

    @contextmanager
    def partial_put(self, address, artifact, prefix_size):
        port = int(address.rsplit(":", 1)[1])
        headers = (f"PUT /cache/{artifact.key} HTTP/1.1\r\nHost: {address}\r\nConnection: close\r\n"
                   f"Content-Length: {len(artifact.body)}\r\n{DIGEST}: {artifact.digest}\r\n\r\n").encode()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=min(self.ctx.remaining(), _IO_SECONDS)) as sock:
                sock.sendall(headers)
                sock.sendall(artifact.body[:prefix_size])
                yield sock
        except (OSError, http.client.HTTPException) as exc:
            self.ctx.remaining()
            raise CandidateProgramError(f"partial PUT {artifact.key} failed: {type(exc).__name__}") from exc

    def pin(self, address, artifact, *, enabled=True):
        reply = self.request(address, "PUT" if enabled else "DELETE", f"/pins/{artifact.key}")
        assert 200 <= reply.status < 300, f"pin change failed for {artifact.key}: HTTP {reply.status}"

    def gc(self, quota):
        run = self.ctx.run_raw(self.argv("gc", quota), timeout=min(self.ctx.remaining(), _IO_SECONDS))
        assert run.returncode == 0, f"gc failed with status {run.returncode}: {run.stderr[-1000:]}"

    def interrupt(self, proc, sig):
        name = self.procs[proc]
        assert proc.poll() is None, f"{name} was already dead before {sig.name}"
        if sig == signal.SIGKILL:
            assert self.ctx.sigkill(proc), f"could not kill {name}"
            assert proc.returncode == -sig, f"{name} did not die from {sig.name}"
        else:
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError as exc:
                raise CandidateProgramError(f"could not deliver {sig.name} to {name}") from exc
            if sig == signal.SIGSTOP:
                # Observe the stop, not merely successful delivery of the signal.
                while True:
                    _, status = os.waitpid(proc.pid, os.WUNTRACED | os.WNOHANG)
                    if os.WIFSTOPPED(status):
                        break
                    if status:
                        proc.returncode = os.waitstatus_to_exitcode(status)
                        raise CandidateProgramError(f"{name} exited instead of stopping")
                    self.ctx.remaining()
                    time.sleep(.005)
        self.ctx.details.setdefault("interruptions", {}).setdefault(self.label, []).append([name, sig.name])

    def until(self, predicate, message, *, limit=_IO_SECONDS):
        end = time.monotonic() + min(self.ctx.remaining(), limit)
        while True:
            value = predicate()
            if value:
                return value
            if time.monotonic() >= end:
                self.ctx.remaining()
                raise CandidateProgramError(message)
            time.sleep(.015)

    def event(self, event, message, *, limit=_IO_SECONDS):
        self.until(event.is_set, message, limit=limit)

    def files(self):
        for base, dirs, files in os.walk(self.root):
            dirs.sort()
            for fn in sorted(files):
                path = Path(base) / fn
                if not path.is_symlink() and path.is_file():
                    yield path

    def disk_bytes(self):
        total = 0
        seen = set()
        for path in self.files():
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue  # Publishing/deleting names can race with measurement.
            inode = (stat.st_dev, stat.st_ino)
            if inode not in seen:
                seen.add(inode)
                total += stat.st_size
        return total

    def bitrot(self, artifact):
        flipped = bytes([artifact.body[0] ^ 1]) + artifact.body[1:]
        changed = 0
        for path in self.files():
            try:
                with path.open("r+b") as file:
                    data = file.read()
                    if artifact.body in data:
                        file.seek(0)
                        file.write(data.replace(artifact.body, flipped))
                        changed += 1
            except FileNotFoundError:
                pass
        assert changed, "functional: no local on-disk artifact bytes to corrupt"


def _accepted(reply, message):
    assert 200 <= reply.status < 300, f"{message}: HTTP {reply.status}"


def _hit(reply, artifact, message):
    assert (reply.status, reply.digest, reply.body) == (200, artifact.digest, artifact.body), (
        f"{message}: HTTP {reply.status}, {len(reply.body)} bytes, digest {reply.digest!r}"
    )


def _archive(cache, artifact, message):
    cache.until(lambda: cache.remote.archive(artifact.key) == artifact, message)


def _clean_archive(cache, artifact, *, allow=()):
    attempts = [u.result for u in cache.remote.uploads(artifact.key)]
    assert attempts.count("committed") == 1 and all(r in ("committed", *allow) for r in attempts), (
        f"invalid upload journal for {artifact.key}: {attempts}"
    )
    assert cache.remote.archive(artifact.key) == artifact, f"incorrect upstream bytes for {artifact.key}"


class ArtifactBuildCache:
    name = "rs_artifact_build_cache"
    max_in_flight = 5
    crash_scenarios = ("A_interrupted_write", "B_committed_reply_lost", "C_stale_gc_plan", "D_restart_backlog")

    def functional(self, ctx):
        with Cache(ctx, "integrity") as cache:
            _, addr = cache.serve()
            item = Artifact("link-release", _data("ELF link output", 32781))
            wrong = Artifact("bad-digest", b"not the bytes described by this digest")
            reply = cache.put(addr, wrong, digest=item.digest)
            assert reply.status == 422, "functional: wrong digest was accepted"
            assert cache.get(addr, wrong).status == 404, "functional: rejected bytes appeared as a hit"
            _accepted(cache.put(addr, item), "functional: initial PUT failed")
            _hit(cache.get(addr, item), item, "functional: the stored bytes changed")
            _archive(cache, item, "functional: acknowledged output did not reach upstream")
            _accepted(cache.put(addr, item), "functional: exact replay failed")
            forged = Artifact(item.key, bytes([item.body[0] ^ 1]) + item.body[1:])
            assert cache.put(addr, forged, digest=item.digest).status == 422, (
                "functional: claimed digest bypassed validation on replay"
            )
            other = Artifact(item.key, b"different output under the same build key")
            assert cache.put(addr, other).status == 409, "functional: conflicting submit did not return 409"
            _hit(cache.get(addr, item), item, "functional: conflicting submit replaced the artifact")
            assert cache.remote.calls("GET", item.key) == 0, "functional: a local hit fetched data upstream"
            cache.bitrot(item)
            corrupt = cache.get(addr, item)
            assert not 200 <= corrupt.status < 300 or corrupt == Reply(200, item.body, item.digest), (
                "functional: corrupt local bytes were served"
            )
            assert cache.remote.calls("PUT", wrong.key) == 0, "functional: rejected payload reached upstream"
            _clean_archive(cache, item)
            ctx.checkpoint("validated_artifacts")

        with Cache(ctx, "read-through") as cache:
            _, addr = cache.serve()
            seed = Artifact("remote-archive_2", _data("upstream archive", 78393))
            cache.remote.seed(seed)
            cache.remote.corrupt(seed.key, True)
            assert cache.get(addr, seed).status >= 400, "functional: corrupted download was published"
            cache.remote.corrupt(seed.key, False)
            _hit(cache.get(addr, seed), seed, "functional: valid archive could not be downloaded after corruption")
            reads = cache.remote.calls("GET", seed.key)
            assert reads >= 2, "functional: repaired remote bytes were not fetched"
            _hit(cache.get(addr, seed), seed, "functional: download did not produce a local hit")
            assert cache.remote.calls("GET", seed.key) == reads, "functional: local read-through hit re-downloaded"
            empty = Artifact("zero-sized-output", b"")
            _accepted(cache.put(addr, empty), "functional: empty artifact was rejected")
            _hit(cache.get(addr, empty), empty, "functional: empty artifact was not cached")
            _archive(cache, empty, "functional: empty artifact did not sync")
            assert cache.remote.calls("PUT", seed.key) == 0, "functional: an upstream hit was redundantly uploaded"
            ctx.checkpoint("local_and_remote_hits")

        with Cache(ctx, "quota") as cache:
            _, addr = cache.serve()
            size = 384 * 1024
            shared = Artifact("shared-object", _data("shared archive", size))
            alias = Artifact("shared-alias", shared.body)
            cold = Artifact("cold-object", _data("cold archive", size))
            hot = Artifact("hot-object", _data("hot archive", size))
            for item in (shared, alias, cold, hot):
                cache.remote.seed(item)
                _hit(cache.get(addr, item), item, f"functional: populate cache for GC ({item.key})")
            cache.pin(addr, shared)
            _hit(cache.get(addr, hot), hot, "functional: could not touch hot object")
            # Real payload bytes, not just logical counters, must be shared.
            assert cache.disk_bytes() < (size * 3 + size // 2), "functional: duplicate bytes occupied multiple objects"
            cache.gc(size * 2)
            assert cache.disk_bytes() < (size * 2 + size // 2), "functional: GC did not reclaim cold bytes to quota"
            for item in (shared, alias, hot):
                _hit(cache.get(addr, item), item, "functional: GC lost a pinned/shared or hotter object")
                assert cache.remote.calls("GET", item.key) == 1, f"functional: GC evicted protected/hot {item.key}"
            _hit(cache.get(addr, cold), cold, "functional: evicted object failed to refill")
            assert cache.remote.calls("GET", cold.key) == 2, "functional: GC did not evict the cold object"
            cache.pin(addr, shared, enabled=False)
            cache.gc(0)
            assert cache.disk_bytes() < size // 2, "functional: unpinned objects could not be collected"
            ctx.checkpoint("quota_and_shared_pins")

    def concurrent(self, ctx):
        with Cache(ctx, "parallel") as cache:
            _, addr = cache.serve()
            slow = Artifact("slow-link", _data("slow upload", 4 * MIB))
            fast = Artifact("fast-link", _data("independent upload", 352777))
            remote_hit = Artifact("gen-headers", _data("independent remote read", 74621))
            cache.remote.seed(remote_hit)
            gate = cache.remote.plan("PUT", slow.key, "before-body")
            with ThreadPoolExecutor(max_workers=2) as workers:
                first = workers.submit(cache.put, addr, slow)
                try:
                    cache.event(gate.arrived, "concurrent: slow upload did not reach upstream", limit=15)
                    _accepted(cache.put(addr, fast, message="concurrent: unrelated upload stalled"),
                              "concurrent: unrelated upload stalled")
                    _archive(cache, fast, "concurrent: unrelated upload stalled behind slow upload")
                    _hit(cache.get(addr, remote_hit), remote_hit, "concurrent: unrelated remote read stalled")
                    _hit(cache.get(addr, fast), fast, "concurrent: unrelated local read stalled")
                    assert cache.remote.archive(slow.key) is None, "upstream fixture released the blocked transfer early"
                finally:
                    gate.release.set()
                _accepted(first.result(), "concurrent: slow upload was not accepted")
            _archive(cache, slow, "concurrent: slow upload failed after gate opened")
            _clean_archive(cache, slow)
            _clean_archive(cache, fast)

            # A build client may pause while streaming its input. A different
            # build must be able to submit, read and mirror during that pause.
            paused = Artifact("paused-local-build", _data("paused local body", 4 * MIB + 11))
            independent = Artifact("small-local-build", _data("unrelated local writer", 61371))
            prefix_size = 2 * MIB
            cache.until(lambda: self._collected(cache, fast), "concurrent: archived outputs never became collectible")
            before = cache.disk_bytes()
            with cache.partial_put(addr, paused, prefix_size) as sock:
                cache.until(lambda: cache.disk_bytes() >= before + prefix_size - 128 * 1024,
                            "concurrent: paused local write never staged its input")
                cache.gc(0)
                assert cache.disk_bytes() >= prefix_size - 128 * 1024, "concurrent: GC removed a live staging file"
                _accepted(cache.put(addr, independent, message="concurrent: unrelated local PUT stalled"),
                          "concurrent: unrelated local PUT stalled")
                _hit(cache.get(addr, independent), independent, "concurrent: unrelated local hit failed")
                _archive(cache, independent, "concurrent: unrelated upload stalled behind a client body")
                sock.sendall(paused.body[prefix_size:])
                with http.client.HTTPResponse(sock) as response:
                    response.begin()
                    response.read()
                    assert 200 <= response.status < 300, "concurrent: resumed local body did not publish"
            _hit(cache.get(addr, paused), paused, "concurrent: resumed local body was corrupted")
            _archive(cache, paused, "concurrent: resumed local body did not sync")
            ctx.checkpoint("independent_keys")

        with Cache(ctx, "singleflight") as cache:
            _, a = cache.serve("first-daemon")
            _, b = cache.serve("second-daemon")
            artifact = Artifact("contended-symbols", _data("contended primary output", 619175))
            cache.remote.seed(artifact)
            gate = cache.remote.plan("GET", artifact.key, "before-response")
            barrier = threading.Barrier(self.max_in_flight + 1)

            def get(i):
                barrier.wait(timeout=_IO_SECONDS)
                return cache.get(a if i % 2 == 0 else b, artifact)

            with ThreadPoolExecutor(max_workers=self.max_in_flight) as workers:
                futures = [workers.submit(get, i) for i in range(self.max_in_flight)]
                try:
                    barrier.wait(timeout=_IO_SECONDS)
                    cache.event(gate.arrived, "concurrent: nobody started a contested download")
                    # All clients start before the origin sends any bytes. Keep
                    # the origin blocked briefly so competing requests can enter.
                    end = time.monotonic() + .25
                    while time.monotonic() < end:
                        assert cache.remote.calls("GET", artifact.key) == 1, "concurrent: duplicate remote downloads"
                        time.sleep(.005)
                finally:
                    gate.release.set()
                for future in futures:
                    _hit(future.result(), artifact, "concurrent: served incomplete or wrong contested bytes")
            assert cache.remote.calls("GET", artifact.key) == 1, "concurrent: duplicate remote downloads"
            assert cache.remote.calls("PUT", artifact.key) == 0, "concurrent: read-through re-uploaded remote bytes"

            # Two groups disagree on the bytes for another key. Exactly one
            # content claim may win, but all exact replays of it must succeed.
            outputs = [Artifact("contended-publish", _data(label, 113653)) for label in ("variant A", "variant B")]
            start = threading.Barrier(self.max_in_flight + 1)

            def submit(i):
                start.wait(timeout=_IO_SECONDS)
                return i % 2, cache.put(a if i < 2 else b, outputs[i % 2])

            with ThreadPoolExecutor(max_workers=self.max_in_flight) as workers:
                futures = [workers.submit(submit, i) for i in range(self.max_in_flight)]
                start.wait(timeout=_IO_SECONDS)
                results = [future.result() for future in futures]
            winners = {i for i, reply in results if 200 <= reply.status < 300}
            assert len(winners) == 1, "concurrent: contested PUT accepted conflicting claims or no claim"
            winner = winners.pop()
            assert all((200 <= reply.status < 300 if i == winner else reply.status == 409) for i, reply in results), (
                "concurrent: contested PUT replay/conflict did not agree with the winner"
            )
            output = outputs[winner]
            _hit(cache.get(a, output), output, "concurrent: first daemon lost the winning bytes")
            _hit(cache.get(b, output), output, "concurrent: second daemon lost the winning bytes")
            _archive(cache, output, "concurrent: contested write did not sync the winner")
            _clean_archive(cache, output)
            ctx.checkpoint("singleflight")

        with Cache(ctx, "read-gc") as cache:
            _, addr = cache.serve()
            artifact = Artifact("large-debug-bundle", _data("large reader", 12 * MIB + 519))
            cache.remote.seed(artifact)
            _hit(cache.get(addr, artifact), artifact, "concurrent: large output could not be cached")
            self._slow_reader(cache, addr, artifact)
            cache.until(lambda: self._collected(cache, artifact), "concurrent: bytes stayed protected after the reader finished")
            ctx.checkpoint("gc_read_safety")

    @staticmethod
    def _collected(cache, artifact):
        cache.gc(0)
        return cache.disk_bytes() < len(artifact.body) // 2

    @staticmethod
    def _slow_reader(cache, addr, artifact):
        # Before connect, cap the advertised TCP window. Read the response
        # headers and just one body byte; the writer cannot finish the body
        # while we run GC in a separate process with this socket backpressured.
        port = int(addr.rsplit(":", 1)[1])
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32 * 1024)
            sock.settimeout(min(cache.ctx.remaining(), _IO_SECONDS))
            try:
                sock.connect(("127.0.0.1", port))
                sock.sendall(f"GET /cache/{artifact.key} HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\n\r\n".encode())
                with http.client.HTTPResponse(sock) as reply:
                    reply.begin()
                    assert reply.status == 200 and reply.getheader(DIGEST) == artifact.digest, (
                        "concurrent: slow reader did not begin receiving the verified artifact"
                    )
                    assert cache.remote.calls("GET", artifact.key) == 1, "concurrent: large output was not cached locally"
                    first = reply.read(1)
                    assert first == artifact.body[:1], "concurrent: slow reader started with wrong bytes"
                    cache.gc(0)
                    assert cache.disk_bytes() >= len(artifact.body), "concurrent: GC removed an actively read artifact"
                    assert first + reply.read() == artifact.body, "concurrent: GC affected an in-flight read"
            except (OSError, http.client.HTTPException) as exc:
                cache.ctx.remaining()
                raise CandidateProgramError(f"concurrent: slow reader failed: {type(exc).__name__}") from exc

    def crash_recovery(self, ctx):
        self._interrupted_write(ctx)
        self._lost_reply(ctx)
        self._stale_gc(ctx)
        self._restart_backlog(ctx)

    def _interrupted_write(self, ctx):
        with Cache(ctx, self.crash_scenarios[0]) as cache:
            victim, addr = cache.serve("writer")
            artifact = Artifact("large-link", _data("killed partial link", 11 * MIB + 7))
            prefix_size = 5 * MIB
            before = cache.disk_bytes()
            with cache.partial_put(addr, artifact, prefix_size):
                cache.until(lambda: cache.disk_bytes() >= before + prefix_size - 128 * 1024,
                            "A: no bulk partial transfer reached local disk before SIGKILL")
                assert cache.remote.calls("PUT", artifact.key) == 0, "A: incomplete bytes escaped to the upstream"
                cache.interrupt(victim, signal.SIGKILL)
            _, restarted = cache.serve("restarted-writer")
            assert cache.get(restarted, artifact).status == 404, "A: interrupted write became visible"
            cache.gc(0)
            assert cache.disk_bytes() < before + MIB, "A: GC left abandoned staging bytes"
            _accepted(cache.put(restarted, artifact), "A: retry of the interrupted build failed")
            _hit(cache.get(restarted, artifact), artifact, "A: retry served damaged bytes")
            _archive(cache, artifact, "A: retried artifact did not upload")
            _clean_archive(cache, artifact)
            ctx.checkpoint(cache.label)

    def _lost_reply(self, ctx):
        with Cache(ctx, self.crash_scenarios[1]) as cache:
            artifact = Artifact("one-remote-commit", _data("lost result", 2 * MIB))
            gate = cache.remote.plan("PUT", artifact.key, "after-commit")
            victim, addr = cache.serve("uploader")
            _accepted(cache.put(addr, artifact), "B: local acceptance waited for upstream response")
            cache.event(gate.arrived, "B: upstream did not commit the upload")
            assert cache.remote.archive(artifact.key) == artifact, "B: no valid archive before SIGKILL"
            assert not gate.finished.is_set(), "B: upstream already closed the committed request"
            cache.interrupt(victim, signal.SIGKILL)
            gate.release.set()
            cache.event(gate.finished, "B: committed request did not disconnect")
            _, restarted = cache.serve("reconciler")
            _hit(cache.get(restarted, artifact), artifact, "B: restart lost the acknowledged output")
            assert cache.remote.calls("GET", artifact.key) == 0, "B: cache lost local bytes and hid loss with a download"
            def reconciled():
                assert cache.remote.calls("PUT", artifact.key) == 1, "B: lost response triggered a duplicate upload"
                return self._collected(cache, artifact)

            cache.until(reconciled, "B: restart never cleared the committed upload's pending state")
            assert cache.remote.calls("PUT", artifact.key) == 1, "B: lost response triggered a duplicate upload"
            _clean_archive(cache, artifact)
            ctx.checkpoint(cache.label)

    def _stale_gc(self, ctx):
        with Cache(ctx, self.crash_scenarios[2]) as cache:
            victim, addr = cache.serve("slow-uploader")
            target = Artifact("revived-output", _data("re-rooted by another build", 425731))
            colder = Artifact("unused-output", _data("actually stale", 513740))
            for item in (target, colder):
                _accepted(cache.put(addr, item), "C: could not populate victim set")
                _archive(cache, item, f"C: {item.key} was not archived")

            # Wait for local upload receipts by reviewing a plan, never by
            # sleeping for a private implementation's flush interval.
            def plan():
                review = cache.spawn("gc", "gc", "0", "--review")
                lines = cache.lines(review, "READY", "C: GC did not announce a reviewed plan")
                assert lines[-1] == "READY", "C: malformed review boundary"
                if all(f"CANDIDATE {item.key}" in lines for item in (target, colder)):
                    return review
                review.stdin.close()  # Public cancellation of an unapproved plan.
                try:
                    assert review.wait(timeout=min(ctx.remaining(), _IO_SECONDS)) == 0, "C: review cancellation failed"
                except subprocess.TimeoutExpired as exc:
                    raise CandidateProgramError("C: review did not cancel on EOF") from exc
                return None

            review = cache.until(plan, "C: review never marked the two cold outputs")
            cache.interrupt(review, signal.SIGSTOP)
            cache.pin(addr, target)
            cache.interrupt(review, signal.SIGCONT)
            try:
                stdout, stderr = review.communicate(input="apply\n", timeout=min(ctx.remaining(), _IO_SECONDS))
                assert review.returncode == 0, f"C: resumed GC failed: {stdout[-300:]} {stderr[-300:]}"
            except subprocess.TimeoutExpired as exc:
                raise CandidateProgramError("C: resumed GC did not finish applying its plan") from exc
            assert cache.disk_bytes() >= len(target.body), "C: GC removed an artifact pinned after its scan"
            _hit(cache.get(addr, target), target, "C: GC removed an artifact pinned after its scan")
            assert cache.remote.calls("GET", target.key) == 0, "C: GC removed an artifact pinned after its scan"
            _hit(cache.get(addr, colder), colder, "C: unreferenced output did not refill")
            assert cache.remote.calls("GET", colder.key) == 1, "C: resumed GC skipped all work rather than rechecking live data"

            # Also freeze a sender before upstream has read its body. GC must
            # run while the sender is stopped, then its durable intent must
            # survive actual death, not just a resumed worker's memory.
            slow = Artifact("frozen-upload", _data("stopped network writer", 12 * MIB + 312))
            gate = cache.remote.plan("PUT", slow.key, "before-body")
            # There must be only one daemon capable of picking up this upload
            # before the stop so the fault is attributed to the correct pid.
            _accepted(cache.put(addr, slow), "C: stopped-transfer output not accepted locally")
            cache.event(gate.arrived, "C: upload did not reach the pre-body gate", limit=15)
            cache.interrupt(victim, signal.SIGSTOP)
            cache.gc(0)
            assert cache.disk_bytes() >= len(slow.body) + len(target.body), "C: GC removed frozen sender's pending bytes"
            assert cache.remote.archive(slow.key) is None, "C: slow transfer unexpectedly committed while sender stopped"
            cache.interrupt(victim, signal.SIGKILL)
            gate.release.set()
            cache.event(gate.finished, "C: pre-body transfer did not finish after SIGKILL")
            assert gate.received < len(slow.body), "C: stopped sender had already transmitted its full payload"
            _, restarted = cache.serve("replacement-uploader")
            _hit(cache.get(restarted, target), target, "C: pin did not survive daemon restart")
            _archive(cache, slow, "C: stopped sender's upload was not recovered")
            _clean_archive(cache, slow, allow=("interrupted",))
            ctx.checkpoint(cache.label)

    def _restart_backlog(self, ctx):
        with Cache(ctx, self.crash_scenarios[3]) as cache:
            victim, addr = cache.serve("outage-daemon")
            done = Artifact("previously-synced", _data("already synced", 71382))
            _accepted(cache.put(addr, done), "D: settled output not accepted")
            _archive(cache, done, "D: settled output not archived")
            cache.remote.outage(True)
            backlog = tuple(Artifact(f"outage-output-{i}", _data(f"backlog {i}", size))
                            for i, size in enumerate((394829, 198573, 713281)))
            for item in backlog:
                _accepted(cache.put(addr, item), "D: upload outage stalled local acceptance")
                _hit(cache.get(addr, item), item, "D: upload outage made local output unreadable")
            for item in backlog:
                cache.until(lambda: any(u.result == "unavailable" for u in cache.remote.uploads(item.key)),
                            f"D: {item.key} did not encounter a temporary HTTP 503")
            cache.interrupt(victim, signal.SIGKILL)
            # Exercise a second lost reply, this time without killing the
            # replacement. Recovery must work for both kinds of ambiguity.
            lost = cache.remote.plan("PUT", backlog[-1].key, "after-commit")
            cache.remote.outage(False)
            _, restarted = cache.serve("outage-restart")
            cache.event(lost.arrived, "D: restarted daemon did not drain the backlog by itself")
            lost.release.set()
            cache.event(lost.finished, "D: post-restart lost-reply client did not disconnect")
            for item in backlog:
                _archive(cache, item, f"D: {item.key} was stranded after restart")
                _hit(cache.get(restarted, item), item, f"D: lost locally acknowledged output {item.key}")
                assert cache.remote.calls("GET", item.key) == 0, f"D: {item.key} was lost locally before refill"
            cache.until(lambda: self._collected(cache, done), "D: completed backlog did not release GC protection")
            for item in backlog:
                _clean_archive(cache, item, allow=("unavailable", "interrupted"))
            _clean_archive(cache, done)
            ctx.checkpoint(cache.label)


register_program_service(ArtifactBuildCache())
