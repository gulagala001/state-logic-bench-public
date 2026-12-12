"""Black-box collaboration client, live audit/index, and real process faults."""

from __future__ import annotations

import itertools
import json
import os
import select
import signal
import socket
import subprocess
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit

from slb.program_services import register_program_service

OWNER = "space-admin"
LEFT = "darcy@studio"
RIGHT = "renée@studio"


def _put(block, text):
    return {"op": "put", "block": block, "text": text}


def _delete(block):
    return {"op": "delete", "block": block}


def _edit(version, actor, request, ops):
    return {"version": version, "kind": "edit", "actor": actor, "requestId": request,
            "base": version - 1, "ops": ops}


def _revoke(version, member=LEFT):
    return {"version": version, "kind": "revoke", "actor": OWNER, "member": member}


def _encode(doc):
    return quote(doc, safe="~!*'()")


@dataclass
class _Gate:
    kind: str
    reached: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    connection: socket.socket | None = None

    def holding_live_request(self):
        if not self.reached.is_set() or self.finished.is_set() or self.release.is_set():
            return False
        try:
            # No further request data is expected; detect a FIN from a client
            # that gave up instead of mistaking an abandoned handler for a hold.
            readable, _, _ = select.select([self.connection], [], [], 0)
            return not readable or bool(self.connection.recv(1, socket.MSG_PEEK))
        except OSError:
            return False


class _Audit:
    def __init__(self):
        self.lock = threading.Lock()
        self.bootstrap = {}
        self.journal = defaultdict(list)
        self.keys = {}
        self.faults = defaultdict(deque)
        self.gates = []
        self.outage = set()
        self.unavailable = defaultdict(int)
        self.violations = []
        self.applied_during_hold = set()

    def seed(self, doc, owner, editors):
        with self.lock:
            self.bootstrap[doc] = owner, {owner, *editors}

    def inject(self, doc, version, kind):
        gate = _Gate(kind)
        with self.lock:
            self.faults[doc, version].append(gate)
            self.gates.append(gate)
        return gate

    def set_outage(self, doc, enabled):
        with self.lock:
            (self.outage.add if enabled else self.outage.discard)(doc)

    def attempt(self, doc, version):
        with self.lock:
            if doc in self.outage:
                return None, True
            queue = self.faults[doc, version]
            return queue.popleft() if queue else None, False

    def apply(self, doc, key, event):
        with self.lock:
            stream = self.journal[doc]
            version = event["version"]
            receipt = {"version": version}
            prior = self.keys.get(key)
            error = None
            if prior == (doc, event):
                return 200, receipt  # A transport retry, not a second side effect.
            if prior:
                error = "idempotency key reused for another event"
            elif doc not in self.bootstrap:
                error = "event for unknown document"
            elif version <= len(stream):
                error = "duplicate revision with a new idempotency key"
            elif version != len(stream) + 1:
                error = "out-of-order revision"
            else:
                owner, original = self.bootstrap[doc]
                current = original - {e["member"] for e in stream if e["kind"] == "revoke"}
                if event["kind"] == "edit":
                    if event["actor"] not in current:
                        error = "edit by non-member or revoked member"
                    elif event["base"] != version - 1:
                        error = "edit applied against wrong base"
                    elif any(e["kind"] == "edit" and (e["actor"], e["requestId"]) ==
                             (event["actor"], event["requestId"]) for e in stream):
                        error = "request applied twice"
                elif event["actor"] != owner or event["member"] not in current - {owner}:
                    error = "invalid membership removal"
            if error:
                self.violations.append((doc, error, event))
                return 409, {"error": error}
            if any(gate.kind == "before" and gate.holding_live_request() for gate in self.gates):
                self.applied_during_hold.add((doc, version))
            stream.append(event)
            self.keys[key] = doc, event
            return 200, receipt

    def observation(self):
        with self.lock:
            return {doc: list(events) for doc, events in self.journal.items() if events}, list(self.violations)

    def during_hold(self):
        with self.lock:
            return set(self.applied_during_hold)

    def outage_count(self, doc):
        with self.lock:
            return self.unavailable[doc]

    def release_all(self):
        for gate in self.gates:
            gate.release.set()


def _valid(event):
    if not isinstance(event, dict) or type(event.get("version")) is not int or event["version"] < 1:
        return False
    if not isinstance(event.get("actor"), str) or not event["actor"]:
        return False
    common = {"version", "kind", "actor"}
    if event.get("kind") == "revoke":
        return set(event) == common | {"member"} and isinstance(event["member"], str) and bool(event["member"])
    if event.get("kind") != "edit" or set(event) != common | {"base", "requestId", "ops"}:
        return False
    if (type(event["base"]) is not int or not isinstance(event["requestId"], str) or not event["requestId"] or
            not isinstance(event["ops"], list) or not event["ops"]):
        return False
    for op in event["ops"]:
        if not isinstance(op, dict) or not isinstance(op.get("block"), str) or not op["block"]:
            return False
        if op.get("op") == "put" and set(op) == {"op", "block", "text"} and isinstance(op["text"], str):
            continue
        if op.get("op") != "delete" or set(op) != {"op", "block"}:
            return False
    return True


class _HTTP(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        audit = self.server.audit
        path = urlsplit(self.path).path.split("/")
        if len(path) != 4 or path[1] != "documents" or path[3] != "events" or not path[2]:
            return self.reply(404, {"error": "unknown route"})
        doc = unquote(path[2])
        try:
            length = int(self.headers.get("Content-Length", "0"))
            key = self.headers.get("Idempotency-Key")
            if not key or not 0 < length <= 2 * 1024 * 1024:
                raise ValueError("invalid event size or key")
            self.connection.settimeout(4)
            event = json.loads(self.rfile.read(length))
            if not _valid(event):
                raise ValueError("invalid document event")
        except (ValueError, TimeoutError, ConnectionResetError) as exc:
            with audit.lock:
                audit.violations.append((doc, "invalid request", str(exc)))
            try:
                self.reply(400, {"error": str(exc)})
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        gate, unavailable = audit.attempt(doc, event["version"])
        try:
            if unavailable:
                self.reply(503, {"error": "index temporarily unavailable"})
                with audit.lock:
                    audit.unavailable[doc] += 1
                return
            if gate and gate.kind == "before":
                gate.connection = self.connection
                gate.reached.set()
                gate.release.wait()
            status, receipt = audit.apply(doc, key, event)
            if gate and gate.kind in ("after", "drop"):
                gate.connection = self.connection
                gate.reached.set()
                if gate.kind == "after":
                    gate.release.wait()
                self.close_connection = True  # Drop after applying, without a response.
                return
            self.reply(status, receipt)
        except (BrokenPipeError, ConnectionResetError):
            pass  # A worker can die or time out while the event is in flight.
        finally:
            if gate:
                gate.finished.set()


@dataclass(frozen=True)
class _Result:
    ok: bool
    value: dict


class _Session:
    def __init__(self, ctx, name, url):
        self.ctx = ctx
        self.root = ctx.workdir / name
        self.root.mkdir()
        self.env = {"WORKSPACE_DIR": str(self.root), "AUDIT_URL": url}
        self.argv = ["node", "cli.ts"]
        self.procs = set()
        self.workers = {}
        self.log_id = itertools.count()

    @staticmethod
    def _parse(args, code, stdout, stderr):
        assert code in (0, 1), f"{args[:4]}: process failed (rc={code}): {stderr[-750:]}"
        try:
            value = json.loads(stdout if code == 0 else stderr.strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise AssertionError(f"{args[:4]}: expected JSON output, got {stdout[-350:]!r} / {stderr[-350:]!r}") from exc
        assert isinstance(value, dict), f"{args[:4]}: expected JSON object, got {value!r}"
        return _Result(code == 0, value)

    def call(self, *args):
        args = tuple(map(str, args))
        result = self.ctx.run_raw([*self.argv, *args], cwd=self.ctx.candidate_dir, env=self.env, timeout=5)
        return self._parse(args, result.returncode, result.stdout, result.stderr)

    def expect(self, *args, error=None, label="command"):
        result = self.call(*args)
        if error is None:
            assert result.ok, f"{label}: {args[:4]} unexpectedly rejected: {result.value}"
        else:
            assert not result.ok and result.value.get("error") == error, (
                f"{label}: {args[:4]} expected {error}, got {result}"
            )
        return result.value

    def create(self, audit, doc, *editors):
        _receipt(self.expect("create", doc, OWNER, *editors), doc, 0)
        audit.seed(doc, OWNER, editors)

    def push(self, doc, actor, request, base, ops, *, error=None, label="push"):
        return self.expect("push", doc, actor, request, base, json.dumps(ops, ensure_ascii=False), error=error, label=label)

    def history(self, doc, events, *, actor=OWNER, since=0, label="pull"):
        result = self.expect("pull", doc, actor, since, label=label)
        _receipt(result, doc, len(events), label=label)
        assert result.get("changes") == events[since:], f"{label}: split, missing or unexpected history: {result}"
        return result

    def spawn(self, *args, log=None):
        self.ctx.remaining()
        proc = subprocess.Popen([*self.argv, *map(str, args)], cwd=self.ctx.candidate_dir,
                                env=self.ctx._base_env(self.env), stdin=subprocess.PIPE if log is None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE if log is None else log, stderr=subprocess.PIPE if log is None else log,
                                start_new_session=True)
        self.procs.add(proc)
        return proc

    def worker(self):
        path = self.root.parent / f"{self.root.name}-worker-{next(self.log_id)}.log"
        with path.open("wb") as log:
            proc = self.spawn("run", log=log)
        self.workers[proc] = path
        return proc

    def until(self, predicate, label, *, seconds=7):
        end = time.monotonic() + min(seconds, self.ctx.remaining())
        while time.monotonic() < end:
            for proc, path in self.workers.items():
                if proc.poll() is not None:
                    with path.open("rb") as log:
                        log.seek(max(0, path.stat().st_size - 900))
                        tail = log.read().decode(errors="replace")
                    raise AssertionError(f"{label}: daemon exited (rc={proc.returncode}): {tail}")
            if predicate():
                return
            time.sleep(0.025)
        self.ctx.remaining()
        raise AssertionError(label)

    def kill(self, proc):
        assert self.ctx.sigkill(proc) and proc.returncode == -signal.SIGKILL, "SIGKILL did not kill a live process"
        self.procs.remove(proc)
        self.workers.pop(proc, None)
        self.close_pipes(proc)

    def pause(self, proc):
        assert proc.poll() is None, "process exited before SIGSTOP"
        os.killpg(proc.pid, signal.SIGSTOP)

        def stopped():
            pid, status = os.waitpid(proc.pid, os.WNOHANG | os.WUNTRACED)
            return pid == proc.pid and os.WIFSTOPPED(status) and os.WSTOPSIG(status) == signal.SIGSTOP

        self.until(stopped, "C: did not observe worker stopped by SIGSTOP")

    def wait_ready(self, proc):
        end = time.monotonic() + min(self.ctx.remaining(), 5)
        seen = b""
        while len(seen) < len(b"READY\n") and time.monotonic() < end:
            readable, _, _ = select.select([proc.stdout], [], [], max(end - time.monotonic(), 0))
            if not readable:
                break
            chunk = os.read(proc.stdout.fileno(), len(b"READY\n") - len(seen))
            if not chunk:
                break
            seen += chunk
        assert seen == b"READY\n", f"C: streaming push did not signal readiness, got {seen!r}"

    def streamed_result(self, proc, ops):
        try:
            stdout, stderr = proc.communicate(json.dumps(ops, ensure_ascii=False).encode("utf-8"),
                                              timeout=min(5, self.ctx.remaining()))
        except subprocess.TimeoutExpired as exc:
            raise AssertionError("C: resumed streaming push did not finish") from exc
        self.procs.remove(proc)
        return self._parse(("streamed push",), proc.returncode, stdout.decode("utf-8", "replace"),
                           stderr.decode("utf-8", "replace"))

    @staticmethod
    def close_pipes(proc):
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    def close(self):
        for proc in self.procs:
            # Do not signal a recycled process group after a normal exit.
            if proc.poll() is None:
                self.ctx.sigkill(proc)
            self.close_pipes(proc)
        self.procs.clear()
        self.workers.clear()


@contextmanager
def _session(ctx, name):
    with _HTTP(("127.0.0.1", 0), _Handler) as server:
        audit = server.audit = _Audit()
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        session = _Session(ctx, name, f"http://127.0.0.1:{server.server_port}")
        try:
            yield session, audit
        finally:
            session.close()
            audit.release_all()
            server.shutdown()
            thread.join()


def _receipt(result, doc, version, *, label="receipt"):
    assert (result.get("doc"), result.get("version")) == (doc, version) and type(result["version"]) is int, (
        f"{label}: expected {doc!r} at version {version}, got {result}"
    )


def _indexed(session, audit, expected, label):
    def observed():
        journal, violations = audit.observation()
        assert not violations, f"{label}: audit rejected illegal side effect: {violations[0]}"
        assert all(doc in expected and expected[doc][:len(events)] == events for doc, events in journal.items()), (
            f"{label}: unexpected downstream history: {journal}"
        )
        return journal == expected

    session.until(observed, f"{label}: downstream did not converge")


class _CollabSyncGateway:
    name = "ts_collab_sync_gateway"
    max_in_flight = 8
    crash_scenarios = ("A_commit_reply_lost", "B_revoke_interrupted", "C_frozen_old_push", "D_torn_tail_and_outage")

    def functional(self, ctx):
        with _session(ctx, "functional") as (s, audit):
            doc = "Design / accueil #41"
            s.expect("pull", doc, OWNER, error="NOT_FOUND")
            s.create(audit, doc, LEFT, RIGHT)
            s.expect("create", doc, RIGHT, error="EXISTS")
            s.history(doc, [], actor=RIGHT)
            s.expect("pull", doc, "visitor", error="FORBIDDEN")
            first = [_put("heading", "V1: café ☕\nWorkspace"), _put("draft", "offline"), _put("footer", "β")]
            second = [_delete("draft"), _put("heading", "Revised at the station"), _put("spec", "Approved")]
            s.push(doc, LEFT, "invalid", 0, [_put("phantom", "no partial mutation"), {"op": "delete"}], error="INVALID")
            s.history(doc, [])
            receipt = s.push(doc, LEFT, "device-request/18", 0, first)
            _receipt(receipt, doc, 1)
            _indexed(s, audit, {}, "local push does not require an indexing worker")
            a = _edit(1, LEFT, "device-request/18", first)
            s.history(doc, [a], actor=RIGHT)
            ctx.checkpoint("batch_and_incremental_pull")

            s.push(doc, RIGHT, "device-request/18", 0, second, error="CONFLICT")
            b_receipt = s.push(doc, RIGHT, "device-request/18", 1, second)
            _receipt(b_receipt, doc, 2)
            b = _edit(2, RIGHT, "device-request/18", second)
            assert s.push(doc, LEFT, "device-request/18", 0, first, label="exact old-base retry") == receipt
            s.push(doc, LEFT, "device-request/18", 0, second, error="REQUEST_ID_REUSED")
            s.push(doc, LEFT, "device-request/18", 1, first, error="REQUEST_ID_REUSED")
            s.expect("pull", doc, RIGHT, 3, error="CONFLICT")
            s.history(doc, [a, b], since=1)
            ctx.checkpoint("conflict_and_idempotency")

            s.expect("revoke", doc, RIGHT, LEFT, error="FORBIDDEN")
            removal = s.expect("revoke", doc, OWNER, LEFT)
            _receipt(removal, doc, 3)
            assert s.expect("revoke", doc, OWNER, LEFT) == removal
            s.push(doc, LEFT, "unauthorized", 3, first, error="FORBIDDEN")
            s.push(doc, LEFT, "device-request/18", 0, first, error="FORBIDDEN")
            s.expect("pull", doc, LEFT, 2, error="FORBIDDEN")
            final = [_put("last", "member still editing"), _delete("footer")]
            _receipt(s.push(doc, RIGHT, "next-device-edit", 3, final), doc, 4)
            events = [a, b, _revoke(3), _edit(4, RIGHT, "next-device-edit", final)]
            s.history(doc, events, actor=RIGHT)
            s.history(doc, events, actor=RIGHT, since=2)
            s.history(doc, events, since=4)
            ctx.checkpoint("revocation_without_history_loss")

            drop = audit.inject(doc, 2, "drop")
            s.worker()
            _indexed(s, audit, {doc: events}, "normal indexing across a lost response")
            assert drop.finished.is_set(), "functional: did not exercise lost response"
            _receipt(s.expect("revoke", doc, OWNER, RIGHT, "--wait-index"), doc, 5)
            events.append(_revoke(5, RIGHT))
            assert audit.observation() == ({doc: events}, []), "wait-index returned without an index receipt"
            s.expect("pull", doc, RIGHT, 4, error="FORBIDDEN")
            ctx.checkpoint("ordered_index_with_retries")

    def concurrent(self, ctx):
        with _session(ctx, "parallel-documents") as (s, audit):
            slow = "00 / stuck index"
            fast = [f"doc {i} / 日本語" for i in range(1, self.max_in_flight + 1)]
            for doc in [slow, *fast]:
                s.create(audit, doc, LEFT, RIGHT)
            delayed = [audit.inject(slow, 1, "before") for _ in range(20)]
            ops = [_put("title", "never holds up another document")]
            _receipt(s.push(slow, LEFT, "slow", 0, ops), slow, 1)
            s.worker()
            s.until(delayed[0].reached.is_set, "isolation: slow document did not reach the index")
            barrier = threading.Barrier(len(fast))

            def submit(doc):
                batch = [_put("same-block", doc), _put("shared", "separate histories")]
                barrier.wait(timeout=5)
                _receipt(s.push(doc, LEFT, "same-request", 0, batch), doc, 1)
                return _edit(1, LEFT, "same-request", batch)

            with ThreadPoolExecutor(max_workers=self.max_in_flight) as pool:
                expected = {doc: [event] for doc, event in zip(fast, pool.map(submit, fast), strict=True)}
            _indexed(s, audit, expected, "document isolation while slow index is held")
            # Gates never allow the slow stream to make progress in this phase,
            # even if it times out and retries. Release only after fast delivery.
            assert {(doc, 1) for doc in fast} <= audit.during_hold(), (
                "document isolation while slow index is held: fast delivery waited for the slow request to time out"
            )
            assert not any(g.release.is_set() for g in delayed)
            audit.release_all()
            expected[slow] = [_edit(1, LEFT, "slow", ops)]
            _indexed(s, audit, expected, "slow document after release")
            for doc, events in expected.items():
                s.history(doc, events, actor=RIGHT)
            ctx.checkpoint("document_isolation")

        with _session(ctx, "same-document") as (s, audit):
            doc = "Shared roadmap / contention"
            s.create(audit, doc, LEFT, RIGHT)
            contenders = [(LEFT if n % 3 else RIGHT, f"device-{n}",
                           [_put("title", f"branch {n}"), _put(f"block-{n}", "all or nothing")])
                          for n in range(self.max_in_flight - 1)]
            barrier = threading.Barrier(self.max_in_flight)

            def push(item):
                actor, req, ops = item
                barrier.wait(timeout=5)
                return s.call("push", doc, actor, req, 0, json.dumps(ops))

            def remove():
                barrier.wait(timeout=5)
                return s.call("revoke", doc, OWNER, LEFT)

            with ThreadPoolExecutor(max_workers=self.max_in_flight) as pool:
                pushes = [pool.submit(push, item) for item in contenders]
                revoke = pool.submit(remove).result()
                replies = [call.result() for call in pushes]
            assert revoke.ok, f"race: owner removal lost: {revoke}"
            winners = [item for item, reply in zip(contenders, replies, strict=True) if reply.ok]
            assert len(winners) <= 1, f"race: multiple pushes accepted the same base: {winners}"
            if winners:
                actor, req, ops = winners[0]
                events = [_edit(1, actor, req, ops), _revoke(2)]
            else:
                events = [_revoke(1)]
            _receipt(revoke.value, doc, len(events), label="race: revocation linearization")
            for (actor, req, _), reply in zip(contenders, replies, strict=True):
                if reply.ok:
                    _receipt(reply.value, doc, 1)
                else:
                    acceptable = {"CONFLICT"} if actor == RIGHT else {"CONFLICT", "FORBIDDEN"}
                    if actor == LEFT and not winners:
                        acceptable = {"FORBIDDEN"}
                    assert reply.value.get("error") in acceptable, f"race: wrong rejection for {req}: {reply}"
            s.history(doc, events, actor=RIGHT, label="race: all and only acknowledged revisions")
            s.push(doc, LEFT, "post-revocation", len(events), [_put("title", "must fail")], error="FORBIDDEN")

            batch = [_delete("title"), _put("new", "rebased device edit")]
            barrier = threading.Barrier(self.max_in_flight)
            base = len(events)

            def replay(_):
                barrier.wait(timeout=5)
                return s.push(doc, RIGHT, "retry-after-race", base, batch)

            with ThreadPoolExecutor(max_workers=self.max_in_flight) as pool:
                for receipt in pool.map(replay, range(self.max_in_flight)):
                    _receipt(receipt, doc, base + 1, label="concurrent replay")
            events.append(_edit(base + 1, RIGHT, "retry-after-race", batch))
            s.history(doc, events, actor=RIGHT)
            s.worker()
            s.worker()
            _indexed(s, audit, {doc: events}, "contention settles in a single audit order")
            ctx.checkpoint("same_document_race_and_replay")

    def crash_recovery(self, ctx):
        probes = (self._commit_reply_lost, self._revoke_interrupted, self._frozen_push, self._torn_tail)
        for name, probe in zip(self.crash_scenarios, probes, strict=True):
            with _session(ctx, name) as (s, audit):
                evidence = ctx.details.setdefault("interruptions", {}).setdefault(name, [])
                probe(s, audit, evidence)
            ctx.checkpoint(name)

    @staticmethod
    def _commit_reply_lost(s, audit, evidence):
        doc = "Design / mobile receipt lost"
        s.create(audit, doc, LEFT, RIGHT)
        ops = [_put("heading", "confirmed offline"), _put("caption", "once only")]
        later = [_delete("caption"), _put("heading", "surviving backlog")]
        _receipt(s.push(doc, LEFT, "receipt-lost", 0, ops), doc, 1)
        _receipt(s.push(doc, RIGHT, "next", 1, later), doc, 2)
        events = [_edit(1, LEFT, "receipt-lost", ops), _edit(2, RIGHT, "next", later)]
        held = audit.inject(doc, 1, "after")
        worker = s.worker()
        s.until(held.holding_live_request, "A: index did not apply revision while withholding its reply")
        assert audit.observation() == ({doc: events[:1]}, []), "A: expected only revision 1 booked at kill boundary"
        s.kill(worker)
        evidence.append({"signal": "SIGKILL", "boundary": "acknowledged edit indexed; reply still withheld"})
        held.release.set()
        s.until(held.finished.is_set, "A: withheld index connection did not finish")
        s.history(doc, events, actor=RIGHT, label="A: acknowledged edits survived SIGKILL")
        _receipt(s.push(doc, LEFT, "receipt-lost", 0, ops), doc, 1)
        s.worker()
        _indexed(s, audit, {doc: events}, "A: lost index reply after SIGKILL")

    @staticmethod
    def _revoke_interrupted(s, audit, evidence):
        doc = "Workspace / offboarding"
        s.create(audit, doc, LEFT, RIGHT)
        initial = [_put("title", "member contribution to retain"), _put("block", "reviewed")]
        _receipt(s.push(doc, LEFT, "prior", 0, initial), doc, 1)
        events = [_edit(1, LEFT, "prior", initial)]
        worker = s.worker()
        _indexed(s, audit, {doc: events}, "B: initial edit indexed")
        s.kill(worker)
        before = audit.inject(doc, 2, "before")
        command = s.spawn("revoke", doc, OWNER, LEFT, "--wait-index")
        s.until(before.holding_live_request, "B: revoke command did not reach the index receipt boundary")
        assert audit.observation() == ({doc: events}, []), "B: removal reached index before the hold released"
        s.kill(command)
        evidence.append({"signal": "SIGKILL", "boundary": "revoke command waiting for index before exit"})
        # Keep the old request held: the restarted CLI must use a locally
        # durable removal, not learn it from an already updated index.
        s.push(doc, LEFT, "old-device", 2, initial, error="FORBIDDEN", label="B: revoked member resurrected on restart")
        s.expect("pull", doc, LEFT, error="FORBIDDEN", label="B: revoked member can still pull")
        events = [*events, _revoke(2)]
        assert s.expect("revoke", doc, OWNER, LEFT) == {"doc": doc, "version": 2}
        later = [_delete("block"), _put("next", "trusted member")]
        _receipt(s.push(doc, RIGHT, "continue", 2, later), doc, 3)
        events.append(_edit(3, RIGHT, "continue", later))
        s.history(doc, events, actor=RIGHT, label="B: retained edits and persistent removal")
        before.release.set()
        s.until(before.finished.is_set, "B: paused revocation delivery did not finish")
        s.worker()
        _indexed(s, audit, {doc: events}, "B: restart after interrupted revocation")

    @staticmethod
    def _frozen_push(s, audit, evidence):
        doc = "Workspace / suspended client"
        s.create(audit, doc, LEFT, RIGHT)
        first = [_put("frame", "version seen by both clients")]
        _receipt(s.push(doc, LEFT, "before-offline", 0, first), doc, 1)
        worker = s.spawn("push", doc, LEFT, "frozen-offline", 1)
        s.wait_ready(worker)
        s.pause(worker)
        evidence.append({"signal": "SIGSTOP", "boundary": "old streaming push ready; batch not consumed"})
        _receipt(s.expect("revoke", doc, OWNER, LEFT), doc, 2)
        current = [_put("frame", "updated while older worker was frozen"), _put("extra", "preserve this too")]
        _receipt(s.push(doc, RIGHT, "newer", 2, current), doc, 3)
        events = [_edit(1, LEFT, "before-offline", first), _revoke(2), _edit(3, RIGHT, "newer", current)]
        s.history(doc, events, actor=RIGHT)
        s.worker()
        _indexed(s, audit, {doc: events}, "C: newer authorized history while old worker is stopped")
        os.killpg(worker.pid, signal.SIGCONT)
        evidence.append({"signal": "SIGCONT", "boundary": "removal and new authorized revision durable and indexed"})
        old = s.streamed_result(worker, [_put("frame", "stale overwrite"), _delete("extra")])
        assert not old.ok and old.value.get("error") == "FORBIDDEN", f"C: resumed stale push bypassed revocation: {old}"
        s.history(doc, events, actor=RIGHT, label="C: resumed stale worker damaged history")
        witness = [_put("witness", "still accepting legitimate edits")]
        _receipt(s.push(doc, RIGHT, "after-resume", 3, witness), doc, 4)
        events.append(_edit(4, RIGHT, "after-resume", witness))
        s.history(doc, events, actor=RIGHT, since=2)
        _indexed(s, audit, {doc: events}, "C: no stale side effects after resume")

    @staticmethod
    def _torn_tail(s, audit, evidence):
        doc = "Offline / outage and torn tail"
        s.create(audit, doc, LEFT, RIGHT)
        first = [_put("meeting", "confirmed before outage"), _put("details", "Prüfung")]
        _receipt(s.push(doc, LEFT, "before-outage", 0, first), doc, 1)
        events = [_edit(1, LEFT, "before-outage", first)]
        worker = s.worker()
        _indexed(s, audit, {doc: events}, "D: anchor before outage")
        audit.set_outage(doc, True)
        pending = [_delete("meeting"), _put("title", "confirmed during outage")]
        _receipt(s.push(doc, RIGHT, "during-outage", 1, pending), doc, 2)
        _receipt(s.expect("revoke", doc, OWNER, LEFT), doc, 3)
        events = [*events, _edit(2, RIGHT, "during-outage", pending), _revoke(3)]
        s.until(lambda: audit.outage_count(doc) >= 2, "D: in-flight backlog did not hit temporary 503 twice")
        assert audit.observation() == ({doc: events[:1]}, []), "D: outage unexpectedly accepted more work"
        s.kill(worker)
        evidence.append({"signal": "SIGKILL", "boundary": "backlog acknowledged; index returning 503"})
        # This is the maintenance interchange file from the starter, not an
        # injection into private state. Simulate a partial UTF-8 JSON record.
        path = s.root / f"{_encode(doc)}.jsonl"
        assert path.is_file(), "D: missing documented document change file"
        with path.open("ab") as log:
            log.write(b'{"version":4,"kind":"edit","actor":"ren\xc3')
            log.flush()
            os.fsync(log.fileno())
        worker = s.worker()
        failures = audit.outage_count(doc)
        s.until(lambda: audit.outage_count(doc) > failures, "D: restart did not retry backlog during outage")
        s.history(doc, events, actor=RIGHT, label="D: damaged tail must not discard acknowledged changes")
        s.expect("pull", doc, LEFT, error="FORBIDDEN")
        audit.set_outage(doc, False)
        _indexed(s, audit, {doc: events}, "D: backlog after 503 recovery")
        last = [_put("post-restart", "only intact revisions remain"), _delete("details")]
        _receipt(s.push(doc, RIGHT, "clean-tail", 3, last), doc, 4)
        events.append(_edit(4, RIGHT, "clean-tail", last))
        _indexed(s, audit, {doc: events}, "D: clean append after repaired tail")
        s.kill(worker)
        s.history(doc, events, actor=RIGHT, label="D: repaired history across a second restart")
        s.worker()
        witness = [_put("following-restart", "index cursor and version both recovered")]
        _receipt(s.push(doc, RIGHT, "following-restart", 4, witness), doc, 5)
        events.append(_edit(5, RIGHT, "following-restart", witness))
        _indexed(s, audit, {doc: events}, "D: exact history after second restart")


register_program_service(_CollabSyncGateway())
