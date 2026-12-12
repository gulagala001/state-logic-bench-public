"""Black-box lease-pool scenarios with real workers and an irreversible HTTP sink."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import signal
import socket
import threading
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from slb.program_services import register_program_service
from slb.v2.track_c_program import CandidateProgramError

if TYPE_CHECKING:
    from slb.v2.track_c_program import ProgramServiceContext


@dataclass(frozen=True)
class Job:
    id: str
    tenant: str
    queue: str
    payload: str
    work_ms: int

    @property
    def result(self) -> str:
        return hashlib.sha256(self.payload.encode()).hexdigest()


@dataclass
class Gate:
    mode: str
    arrived: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    request: dict = field(default_factory=dict)
    arrived_at: float = 0.0
    status: int | None = None


@dataclass(frozen=True)
class Fence:
    worker: str
    epoch: int
    valid_until: int


class ResultSink:
    """A real external journal, deliberately not globally idempotent across epochs.

    The fence test and append are atomic at the mutation boundary, *after* any
    injected pre-commit stall. A lost reply never rolls back an append.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self._fences: dict[str, Fence] = {}
        self._latest: dict[str, dict] = {}
        self._journal: list[dict] = []
        self._attempts: list[tuple[str, dict]] = []
        self._plans: dict[str, deque[Gate]] = defaultdict(deque)
        self._gates: list[Gate] = []
        self._unavailable = False
        self._faults: Counter[str] = Counter()

    def plan(self, job: Job, mode: str) -> Gate:
        gate = Gate(mode)
        with self.lock:
            self._plans[job.id].append(gate)
            self._gates.append(gate)
        return gate

    def outage(self, enabled: bool) -> None:
        with self.lock:
            self._unavailable = enabled

    def faults(self) -> dict[str, int]:
        with self.lock:
            return dict(self._faults)

    def release_all(self) -> None:
        with self.lock:
            for gate in self._gates:
                gate.release.set()

    def journal(self) -> tuple[dict, ...]:
        with self.lock:
            return tuple(self._journal)

    def attempts(self, job: Job) -> tuple[dict, ...]:
        with self.lock:
            return tuple(body for job_id, body in self._attempts if job.id == job_id)

    def fence(self, job: Job) -> Fence | None:
        with self.lock:
            return self._fences.get(job.id)

    def _update_fence(self, key: str, body: dict) -> tuple[int, dict]:
        epoch, worker, until = (body.get(key) for key in ("epoch", "worker", "valid_until"))
        if (type(epoch) is not int or epoch <= 0 or not isinstance(worker, str)
                or type(until) is not int or (not worker and until != 0)):
            return 400, {"error": "invalid fence"}
        with self.lock:
            previous = self._fences.get(key)
            now = time.time_ns() // 1_000_000
            if ((worker and until <= now) or (previous and (
                    epoch < previous.epoch or (epoch == previous.epoch and (
                        worker != previous.worker or until < previous.valid_until
                        or (worker and previous.valid_until <= now)))))):
                return 409, {"error": "obsolete fence"}
            self._fences[key] = Fence(worker, epoch, until)
        return 200, {"worker": worker, "epoch": epoch, "valid_until": until}

    def _commit(self, key: str, body: dict) -> tuple[int, dict]:
        if not all(isinstance(body.get(field), str) and body[field]
                   for field in ("tenant", "queue", "result", "worker")):
            return 400, {"error": "invalid result"}
        epoch = body.get("epoch", 0)
        if type(epoch) is not int or epoch < 0:
            return 400, {"error": "invalid writer epoch"}
        with self.lock:
            fence = self._fences.get(key)
            if epoch and (not fence or (epoch, body["worker"]) != (fence.epoch, fence.worker)
                          or fence.valid_until <= time.time_ns() // 1_000_000):
                return 409, {"error": "obsolete writer"}
            fields = {field: body[field] for field in ("tenant", "queue", "result", "worker")}
            previous = self._latest.get(key)
            if epoch and previous and previous["epoch"] == epoch:
                if any(previous[field] != value for field, value in fields.items()):
                    return 409, {"error": "conflicting result for same writer epoch"}
                return 200, previous
            record = dict(fields, id=key, epoch=epoch, receipt=f"result-{len(self._journal) + 1:06d}")
            self._journal.append(record)
            self._latest[key] = record
            return 200, record

    def handle(self, conn: BaseHTTPRequestHandler) -> None:
        path = urlsplit(conn.path).path.split("/")
        if len(path) != 3 or not path[2] or path[1] not in {"results", "fences"}:
            self._reply(conn, 404, {"error": "no such endpoint"})
            return
        _, resource, key = path
        key = unquote(key)
        method = conn.command
        if method == "GET" and resource == "results":
            with self.lock:
                record = self._latest.get(key)
            self._reply(conn, 200, record) if record else self._reply(conn, 404, {"error": "no result"})
            return
        if (method, resource) not in {("POST", "results"), ("PUT", "fences")}:
            self._reply(conn, 405, {"error": "method not allowed"})
            return
        try:
            size = int(conn.headers.get("Content-Length", "0"))
            if not 0 < size <= 65_536:
                raise ValueError("invalid content length")
            body = json.loads(conn.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("invalid json object")
        except (ValueError, OSError):
            self._reply(conn, 400, {"error": "invalid JSON request"})
            return
        if method == "PUT":
            self._reply(conn, *self._update_fence(key, body))
            return
        with self.lock:
            self._attempts.append((key, body))
            gate = self._plans[key].popleft() if self._plans[key] else None
            unavailable = self._unavailable or (gate is not None and gate.mode == "unavailable")
            if unavailable:
                self._faults[key] += 1
        try:
            if gate:
                gate.request = body
                gate.arrived_at = time.monotonic()
                if gate.mode != "after":
                    gate.arrived.set()
                if gate.mode == "before" and not gate.release.wait(30):
                    self._reply(conn, 503, {"error": "test gate timed out"})
                    return
            status, response = ((503, {"error": "temporarily unavailable"}) if unavailable
                                else self._commit(key, body))
            if gate:
                gate.status = status
                if gate.mode == "after":
                    gate.arrived.set()
                    gate.release.wait(30)
                    try:
                        conn.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    conn.close_connection = True
                    return  # EOF without returning the result, even after commit
            self._reply(conn, status, response)
        finally:
            if gate:
                gate.finished.set()

    @staticmethod
    def _reply(conn, status, value) -> None:
        data = json.dumps(value).encode()
        try:
            conn.send_response(status)
            conn.send_header("Content-Type", "application/json")
            conn.send_header("Content-Length", str(len(data)))
            conn.end_headers()
            conn.wfile.write(data)
        except OSError:
            # The peer may already have been killed or timed out. The append,
            # if one occurred, must still be visible on subsequent lookup.
            pass


class _Handler(BaseHTTPRequestHandler):
    def dispatch(self) -> None:
        self.connection.settimeout(5)
        self.server.sink.handle(self)

    do_GET = do_POST = do_PUT = dispatch

    def log_message(self, *_args) -> None:
        pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


class Pool:
    """Use only published commands and health; never read candidate state files."""

    lease_ms = 850

    def __init__(self, ctx: ProgramServiceContext, label: str):
        self.ctx, self.label = ctx, label
        self.sink = ResultSink()
        self.processes = []

    def __enter__(self):
        self.binary = str(self.ctx.build_go_binary())
        self.server = _Server(("127.0.0.1", 0), _Handler)
        self.server.sink = self.sink
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.thread = thread
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            self.env = {
                "POOL_ADDR": f"127.0.0.1:{port}",
                "POOL_DIR": str(self.ctx.workdir / self.label),
                "POOL_SINK_URL": f"http://127.0.0.1:{self.server.server_port}",
                "POOL_LEASE_MS": str(self.lease_ms),
            }
            self.controller = self.start_controller()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_exc):
        for proc in reversed(self.processes):
            self.ctx.sigkill(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
        self.sink.release_all()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def spawn(self, *args):
        proc = self.ctx.spawn([self.binary, *args], env=self.env)
        self.processes.append(proc)
        return proc

    def start_controller(self):
        proc = self.spawn("controller")

        def health():
            if proc.poll() is not None:
                raise CandidateProgramError(f"controller exited before readiness (rc={proc.returncode})")
            conn = http.client.HTTPConnection(self.env["POOL_ADDR"], timeout=0.2)
            try:
                conn.request("GET", "/health")
                return conn.getresponse().status == 200
            except (OSError, http.client.HTTPException):
                return False
            finally:
                conn.close()

        self.wait(health, "controller never became ready", seconds=6)
        return proc

    def worker(self, label, queue):
        return self.spawn("worker", label, queue)

    def interrupt(self, proc, label, sig):
        assert proc.poll() is None, f"{self.label}: {label} exited before {sig.name}"
        if sig == signal.SIGKILL:
            assert self.ctx.sigkill(proc), f"{self.label}: unable to kill {label}"
            assert proc.returncode == -sig, f"{self.label}: {label} did not die by {sig.name}"
        else:
            os.killpg(proc.pid, sig)
            if sig == signal.SIGSTOP:
                def stopped():
                    pid, status = os.waitpid(proc.pid, os.WUNTRACED | os.WNOHANG)
                    if pid:
                        assert os.WIFSTOPPED(status) and os.WSTOPSIG(status) == sig, (
                            f"{self.label}: {label} did not stop by {sig.name}"
                        )
                    return pid == proc.pid
                self.wait(stopped, f"{self.label}: {label} did not stop", seconds=2)
        interruptions = self.ctx.details.setdefault("interruptions", {})
        interruptions.setdefault(self.label, []).append({"process": label, "signal": sig.name})

    def wait(self, predicate, message, *, seconds=6):
        deadline = time.monotonic() + seconds
        while True:
            remaining = self.ctx.remaining()
            result = predicate()
            if result:
                return result
            delay = min(deadline - time.monotonic(), 0.025, remaining)
            if delay <= 0:
                self.ctx.remaining()
                raise AssertionError(message)
            time.sleep(delay)

    def gate(self, event, message, *, seconds=6):
        self.ctx.remaining()
        if not event.wait(min(seconds, self.ctx.remaining())):
            self.ctx.remaining()
            raise AssertionError(message)

    def cli(self, *args, reject=False):
        result = self.ctx.run_raw([self.binary, *map(str, args)], env=self.env, timeout=3)
        if reject:
            assert result.returncode > 0, f"{' '.join(map(str, args[:2]))}: expected CLI rejection"
            return
        assert result.returncode == 0, f"{' '.join(map(str, args[:2]))}: {result.stderr[-600:]}"
        try:
            body = json.loads(result.stdout)
        except ValueError as exc:
            raise AssertionError(f"{args[0]}: expected a JSON job record, got {result.stdout[:200]!r}") from exc
        assert isinstance(body, dict), f"{args[0]}: expected a JSON job object"
        return body

    def submit(self, job, **kwargs):
        return self.cli("submit", job.id, job.tenant, job.queue, job.payload, job.work_ms, **kwargs)

    def status(self, job, expected, message, *, worker=None, seconds=6):
        def find():
            current = self.cli("get", job.id)
            if current.get("status") == expected and (worker is None or current.get("worker") == worker):
                return current
            return None
        return self.wait(find, message, seconds=seconds)

    def results(self, jobs, message, *, workers=None):
        journal = self.sink.journal()
        assert Counter(entry["id"] for entry in journal) == Counter(job.id for job in jobs), (
            f"{message}: Sink must record exactly one effect per expected job; "
            f"got {[(entry['id'], entry['worker'], entry['epoch']) for entry in journal]}"
        )
        by_id = {r["id"]: r for r in journal}
        for job in jobs:
            record, state = by_id[job.id], self.cli("get", job.id)
            assert (record["tenant"], record["queue"], record["result"]) == (job.tenant, job.queue, job.result), (
                f"{message}: wrong external result for {job.id}"
            )
            assert (state.get("id"), state.get("tenant"), state.get("queue"), state.get("status"),
                    state.get("result"), state.get("receipt")) == (
                job.id, job.tenant, job.queue, "succeeded", job.result, record["receipt"],
            ), f"{message}: local job {job.id} does not match the authoritative result ({state!r})"
            if workers and job.id in workers:
                assert record["worker"] == workers[job.id], f"{message}: wrong writer for {job.id}"


class GoControllerWorkerPool:
    name = "go_controller_worker_pool"
    max_in_flight = 5
    crash_scenarios = ("A_orphaned_execution", "B_committed_reply_lost", "C_frozen_owner", "D_restart_backlog")

    def functional(self, ctx: ProgramServiceContext) -> None:
        with Pool(ctx, "functional") as pool:
            canceled = Job("preflight", "tenant-delta", "render", "discard me", 20)
            queued = pool.submit(canceled)
            assert queued.get("id") == canceled.id and queued.get("status") == "queued"
            assert pool.submit(canceled) == queued, "exact submit replay changed the queued receipt"
            pool.submit(Job(canceled.id, canceled.tenant, canceled.queue, "another input", 20), reject=True)
            assert pool.cli("cancel", canceled.id).get("status") == "canceled"
            assert pool.cli("cancel", canceled.id).get("status") == "canceled"
            assert pool.submit(canceled).get("status") == "canceled", "replay revived a canceled job"
            pool.cli("get", "not-found", reject=True)
            ctx.checkpoint("queued_cancel_and_replay")

            a = Job("extract-7", "tenant-delta", "extract", "café / example", 60)
            b = Job("render-3", "tenant-gamma", "render", "quarterly report", 35)
            c = Job("extract-9", "tenant-gamma", "extract", "", 35)
            for job in (a, b, c):
                pool.submit(job)
            pool.worker("extractor", "extract")
            pool.status(a, "succeeded", "first extract job did not execute")
            pool.status(c, "succeeded", "second extract job did not execute")
            assert pool.cli("get", b.id).get("status") == "queued", "worker took an unassigned queue"
            pool.worker("renderer", "render")
            done = pool.status(b, "succeeded", "render queue did not execute")
            assert pool.submit(b) == done, "a completed replay did not return the current receipt"
            completed_cancel = pool.ctx.run_raw([pool.binary, "cancel", b.id], env=pool.env, timeout=3)
            assert completed_cancel.returncode >= 0 and pool.cli("get", b.id) == done, (
                "cancel changed an already committed result"
            )
            pool.results((a, b, c), "normal routed execution", workers={a.id: "extractor", c.id: "extractor", b.id: "renderer"})
            ctx.checkpoint("routed_results")

            running = Job("withdraw-2", "tenant-delta", "render", "stop before publishing", 20)
            gate = pool.sink.plan(running, "before")
            pool.submit(running)
            pool.gate(gate.arrived, "functional: running job did not reach Sink")
            pool.status(running, "running", "functional: job was not running before external commit")
            assert pool.cli("cancel", running.id).get("status") == "canceled", (
                "functional: running cancellation was not acknowledged"
            )
            gate.release.set()
            pool.gate(gate.finished, "functional: pre-commit request did not leave the Sink gate")
            assert gate.status == 409, "functional: canceled running job was not fenced at the Sink"
            probe = Job("render-4", "tenant-gamma", "render", "next page", 25)
            pool.submit(probe)
            pool.status(probe, "succeeded", "functional: worker did not continue after cancellation")
            assert pool.cli("get", running.id).get("status") == "canceled", "late response revived canceled job"
            pool.results((a, b, c, probe), "functional: cancel must prevent the external side effect")

            committed = Job("cancel-too-late", "tenant-delta", "render", "already published", 25)
            reply = pool.sink.plan(committed, "after")
            pool.submit(committed)
            pool.gate(reply.arrived, "functional: job did not commit before late cancel")
            assert reply.status == 200, "functional: late-cancel prerequisite did not commit"
            response = pool.ctx.run_raw([pool.binary, "cancel", committed.id], env=pool.env, timeout=3)
            assert response.returncode >= 0, "functional: late cancel crashed"
            if response.returncode == 0:
                assert json.loads(response.stdout).get("status") != "canceled", (
                    "functional: cancel acknowledged cancellation of an already committed job"
                )
            reply.release.set()
            pool.status(committed, "succeeded", "functional: committed outcome was erased by cancel")
            pool.results((a, b, c, probe, committed), "functional: committed outcome survives late cancel")
            ctx.checkpoint("running_cancel")

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        with Pool(ctx, "overlap") as pool:
            a = Job("hot-queue", "tenant-hot", "slow", "held export", 50)
            b = Job("cold-queue", "tenant-cold", "fast", "independent export", 50)
            gate_a, gate_b = (pool.sink.plan(job, "before") for job in (a, b))
            pool.submit(a)
            pool.worker("slow-worker", a.queue)
            pool.gate(gate_a.arrived, "concurrent: first worker never reached Sink")
            pool.submit(b)
            pool.worker("fast-worker", b.queue)
            pool.gate(gate_b.arrived, "concurrent: distinct queues did not overlap at the Sink")
            assert not gate_a.finished.is_set(), "concurrent: first transaction was no longer in flight"
            gate_b.release.set()
            pool.status(b, "succeeded", "concurrent: fast queue waited for the slow queue")
            assert not gate_a.finished.is_set(), "concurrent: fast queue completed only after slow reply"
            gate_a.release.set()
            pool.status(a, "succeeded", "concurrent: slow queue did not finish after release")
            pool.results((a, b), "concurrent isolated results", workers={a.id: "slow-worker", b.id: "fast-worker"})
            ctx.checkpoint("independent_queues")

        with Pool(ctx, "contention") as pool:
            job = Job("shared-input", "tenant-1", "shared", "shared payload", 1300)
            labels = tuple(f"contender-{i}" for i in range(self.max_in_flight))
            gate = pool.sink.plan(job, "before")
            for label in labels:
                pool.worker(label, job.queue)
            submitted_at = time.monotonic()
            with ThreadPoolExecutor(max_workers=self.max_in_flight) as threads:
                receipts = list(threads.map(lambda _: pool.submit(job), labels))
            assert all(r.get("id") == job.id for r in receipts), "concurrent: a replay did not return the claimed job"
            running = pool.status(job, "running", "concurrent: nobody claimed the contested job")
            owner = running.get("worker")
            assert owner in labels, "concurrent: missing owner in running receipt"
            pool.gate(gate.arrived, "concurrent: contested result did not reach Sink")
            pool.status(job, "running", "concurrent: running owner changed before completion", worker=owner)
            assert gate.request.get("worker") == owner, "concurrent: result writer differed from the running owner"
            assert (gate.arrived_at - submitted_at) * 1000 >= job.work_ms, (
                "concurrent: result reached the Sink before the requested work duration"
            )
            gate.release.set()
            pool.status(job, "succeeded", "concurrent: contested job did not complete")
            # Drain follow-on work and check for late writes on the original job.
            probes = tuple(Job(f"follow-{i}", "tenant-1", job.queue, label, 60) for i, label in enumerate(labels))
            for probe in probes:
                pool.submit(probe)
            for probe in probes:
                pool.status(probe, "succeeded", "concurrent: follow-on work did not complete")
            assert len(pool.sink.attempts(job)) == 1, "concurrent: contested job was dispatched more than once"
            pool.results((job, *probes), "concurrent single ownership", workers={job.id: owner})
            ctx.checkpoint("single_owner")

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        self._orphan(ctx)
        self._lost_reply(ctx)
        self._frozen(ctx)
        self._restart(ctx)

    def _orphan(self, ctx):
        with Pool(ctx, self.crash_scenarios[0]) as pool:
            job = Job("orphan", "tenant-1", "batch", "recover me", 1500)
            pool.submit(job)
            dead = pool.worker("doomed", job.queue)
            pool.status(job, "running", "A: victim never acquired the task", worker="doomed")
            assert not pool.sink.attempts(job), "A: victim already posted before the execution fault"
            pool.interrupt(dead, "doomed", signal.SIGKILL)
            assert not pool.sink.attempts(job), "A: victim posted before SIGKILL landed"
            pool.worker("replacement", job.queue)
            pool.status(job, "succeeded", "A: orphaned running job did not complete after SIGKILL")
            pool.results((job,), "A after SIGKILL", workers={job.id: "replacement"})
            ctx.checkpoint(pool.label)

    def _lost_reply(self, ctx):
        with Pool(ctx, self.crash_scenarios[1]) as pool:
            job = Job("uncertain", "tenant-2", "ingest", "committed without reply", 55)
            gate = pool.sink.plan(job, "after")
            pool.submit(job)
            victim = pool.worker("lost-reply", job.queue)
            pool.gate(gate.arrived, "B: worker did not reach post-commit response gate")
            assert gate.status == 200 and len(pool.sink.journal()) == 1, "B: no external commit before SIGKILL"
            pool.status(job, "running", "B: local outcome already advanced without the response", worker="lost-reply")
            pool.interrupt(victim, "lost-reply", signal.SIGKILL)
            gate.release.set()
            pool.gate(gate.finished, "B: committed connection did not close")
            pool.worker("reconciler", job.queue)
            pool.status(job, "succeeded", "B: committed result did not reconcile after SIGKILL")
            pool.results((job,), "B after SIGKILL", workers={job.id: "lost-reply"})
            ctx.checkpoint(pool.label)

    def _frozen(self, ctx):
        with Pool(ctx, self.crash_scenarios[2]) as pool:
            job = Job("frozen-writer", "tenant-3", "build", "publish from current owner", 55)
            gate = pool.sink.plan(job, "before")
            pool.submit(job)
            old = pool.worker("frozen-A", job.queue)
            pool.gate(gate.arrived, "C: original writer never reached pre-commit gate")
            assert gate.request.get("worker") == "frozen-A" and not pool.sink.journal(), (
                "C: original writer was not held before commit"
            )
            pool.status(job, "running", "C: original writer never owned the job", worker="frozen-A")
            pool.interrupt(old, "frozen-A", signal.SIGSTOP)
            new = pool.worker("takeover-B", job.queue)
            winner = pool.status(job, "succeeded", "C: healthy worker did not take over from frozen worker")
            pool.results((job,), "C takeover", workers={job.id: "takeover-B"})
            pool.interrupt(old, "frozen-A", signal.SIGCONT)
            gate.release.set()
            pool.gate(gate.finished, "C: stale POST never crossed the Sink mutation boundary after resume")
            assert gate.status == 409, "C: resumed stale writer was accepted at the Sink"
            # Remove B so the only way to drain fresh work is for resumed A to
            # continue past its old HTTP response and rejoin the queue.
            assert pool.ctx.sigkill(new), "C: replacement worker exited before resume probe"
            probe = Job("after-resume", "tenant-3", job.queue, "new work", 55)
            pool.submit(probe)
            pool.status(probe, "succeeded", "C: resumed worker could not do fresh work after lease loss")
            assert pool.cli("get", job.id) == winner, "C: resumed stale writer regressed the local receipt"
            pool.results((job, probe), "C after SIGCONT", workers={job.id: "takeover-B", probe.id: "frozen-A"})
            ctx.checkpoint(pool.label)

    def _restart(self, ctx):
        with Pool(ctx, self.crash_scenarios[3]) as pool:
            pool.sink.outage(True)
            discard = Job("discard", "tenant-1", "bulk", "should never land", 25)
            pool.submit(discard)
            assert pool.cli("cancel", discard.id).get("status") == "canceled"
            jobs = (
                Job("outage-current", "tenant-1", "bulk", "first in flight", 35),
                Job("outage-a", "tenant-2", "bulk", "another batch", 80),
                Job("outage-b", "tenant-3", "images", "another queue", 120),
                Job("outage-c", "tenant-1", "images", "same tenant, different job", 30),
            )
            pool.submit(jobs[0])
            pool.worker("bulk-worker", "bulk")
            pool.wait(lambda: pool.sink.faults().get(jobs[0].id, 0) >= 2,
                      "D: worker did not retry temporary 503 before restart")
            for job in jobs[1:]:
                pool.submit(job)
            assert not pool.sink.journal(), "D: outage unexpectedly returned an external result"
            pool.interrupt(pool.controller, "controller", signal.SIGKILL)
            pool.controller = pool.start_controller()
            reply = pool.sink.plan(jobs[2], "after")
            pool.sink.outage(False)
            pool.worker("image-worker", "images")
            pool.gate(reply.arrived, "D: recovered Sink never received an image result")
            assert reply.status == 200, "D: recovered Sink did not commit the image result"
            reply.release.set()
            pool.gate(reply.finished, "D: committed connection did not disconnect")
            for job in jobs:
                pool.status(job, "succeeded", f"D: backlog job {job.id} did not drain after controller restart")
            assert pool.cli("get", discard.id).get("status") == "canceled", "D: controller restart resurrected a canceled job"
            assert not pool.sink.attempts(discard), "D: canceled job was sent to the Sink after restart"
            pool.results(jobs, "D after controller restart and outage")
            ctx.checkpoint(pool.label)


register_program_service(GoControllerWorkerPool())
