"""Durable subagent runtime, with one serving process per SQLite database.

The task row is both the public snapshot and a durable outbox. Admission saves
an operation and all of its inputs before the worker is contacted. A restart
sends pending operations with exactly the same body; the worker deduplicates
by operation and task ID. A revision fences off late results after cancellation.
"""

from __future__ import annotations

import argparse
import http.client
import json
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from uuid import uuid4


MAX_BODY = 1024 * 1024
WORKER_TIMEOUT = 1.5
WORK_SLOTS = 12
CANCEL_SLOTS = 4

SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL,
    topic TEXT NOT NULL,
    instruction TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT,
    question TEXT,
    error TEXT,
    answer TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    pending TEXT,
    ready_at REAL NOT NULL DEFAULT 0,
    cancel_failures INTEGER NOT NULL DEFAULT 0,
    CHECK ((status = 'running' AND pending IS NOT NULL AND pending IN ('execute', 'clarify'))
        OR (status = 'cancelled' AND (pending IS NULL OR pending = 'cancel'))
        OR (status IN ('completed', 'need_input', 'failed') AND pending IS NULL)),
    CHECK ((status = 'completed') = (result IS NOT NULL)),
    CHECK ((status = 'need_input') = (question IS NOT NULL)),
    CHECK ((status = 'failed') = (error IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS session_tasks ON tasks(session_id, task_id);
CREATE INDEX IF NOT EXISTS task_outbox ON tasks(ready_at, task_id) WHERE pending IS NOT NULL;
CREATE TABLE IF NOT EXISTS reports (
    seq INTEGER PRIMARY KEY,
    report_id TEXT UNIQUE NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    UNIQUE (task_id, kind)
);
CREATE INDEX IF NOT EXISTS report_inbox ON reports(session_id, seq) WHERE acknowledged = 0;
COMMIT;
"""

FIELDS = {"completed": "result", "need_input": "question", "failed": "error"}


class Problem(Exception):
    pass


def require_text(data, *fields):
    values = tuple(data.get(field) for field in fields)
    if any(not isinstance(value, str) or not value for value in values):
        raise Problem(400, "expected text for " + ", ".join(fields))
    for value in values:
        value.encode("utf-8")  # SQLite must be able to store it losslessly.
    return values


def snapshot(row):
    data = {field: row[field] for field in ("task_id", "session_id", "topic", "instruction", "status")}
    if (field := FIELDS.get(row["status"])) is not None:
        data[field] = row[field]
    return data


@dataclass(frozen=True)
class Operation:
    task_id: str
    session_id: str
    topic: str
    instruction: str
    answer: str | None
    revision: int
    pending: str
    cancel_failures: int

    @property
    def key(self):
        return self.task_id, self.revision

    def payload(self):
        data = {"task_id": self.task_id, "session_id": self.session_id}
        if self.pending == "execute":
            data.update(topic=self.topic, instruction=self.instruction)
        elif self.pending == "clarify":
            data["answer"] = self.answer
        return data


class Worker:
    def __init__(self, url):
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.query or parsed.fragment):
            raise ValueError("expected an HTTP downstream base URL")
        self.connection = (http.client.HTTPSConnection if parsed.scheme == "https"
                           else http.client.HTTPConnection)
        self.host, self.port = parsed.hostname, parsed.port
        self.prefix = parsed.path.rstrip("/")

    def call(self, op):
        body = json.dumps(op.payload(), separators=(",", ":")).encode("ascii")
        try:
            with closing(self.connection(self.host, self.port, timeout=WORKER_TIMEOUT)) as conn:
                conn.request("POST", f"{self.prefix}/subagent/{op.pending}", body,
                             {"Content-Type": "application/json"})
                reply = conn.getresponse()
                if not 200 <= reply.status < 300:
                    state = "retryable" if 500 <= reply.status < 600 else "failed"
                    return state, f"worker {op.pending} returned HTTP {reply.status}"
                raw = reply.read(MAX_BODY + 1)
                if len(raw) > MAX_BODY:
                    raise ValueError("oversized worker reply")
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("worker reply must be an object")
                state = data.get("status")
                if op.pending == "cancel" and state == "cancelled":
                    return "cancelled", None
                if op.pending != "cancel" and state == "completed" and isinstance(data.get("output"), str):
                    data["output"].encode("utf-8")
                    return "completed", data["output"]
                if op.pending == "execute" and state == "need_input" and isinstance(data.get("question"), str):
                    data["question"].encode("utf-8")
                    return "need_input", data["question"]
        except TimeoutError:
            return "failed", f"worker {op.pending} timed out"
        except (OSError, http.client.HTTPException) as exc:
            return "failed", f"worker {op.pending} connection failed ({type(exc).__name__})"
        except (ValueError, RecursionError):
            pass
        return "failed", f"worker {op.pending} sent an invalid reply"


class Runtime:
    def __init__(self, db_path, worker):
        self.db_path = db_path
        self.worker = worker
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.scheduler = threading.Thread(target=self.dispatch_pending, name="outbox", daemon=True)
        # Keeping a connection open prevents per-request WAL teardown. All
        # actual operations use their own connection and short transactions.
        self.keeper = self.connect()
        try:
            self.keeper.execute("PRAGMA journal_mode=WAL").fetchone()
            self.keeper.executescript(SCHEMA)
        except BaseException:
            self.keeper.close()
            raise

    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=1.5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA wal_autocheckpoint=64")
        return db

    @contextmanager
    def transaction(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()  # Closing after an exception rolls back the whole transition.

    def start(self):
        self.scheduler.start()

    def close(self):
        if self.scheduler.ident is not None:
            self.stop.set()
            self.wake.set()
            self.scheduler.join()
        self.keeper.close()

    @staticmethod
    def find_task(db, session_id, task_id):
        row = db.execute("SELECT * FROM tasks WHERE task_id = ? AND session_id = ?",
                         (task_id, session_id)).fetchone()
        if row is None:
            raise Problem(404, "unknown task")
        return row

    def submit(self, session_id, body):
        task_id, topic, instruction = require_text(body, "task_id", "topic", "instruction")
        with self.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                db.execute("""INSERT INTO tasks (task_id, session_id, topic, instruction, status, pending)
                              VALUES (?, ?, ?, ?, 'running', 'execute')""",
                           (task_id, session_id, topic, instruction))
            elif (row["session_id"], row["topic"], row["instruction"]) != (session_id, topic, instruction):
                raise Problem(409, "task ID is already bound to another request")
            elif row["status"] == "failed" and row["answer"] is None:
                self.start_work(db, task_id, "execute", None)
            result = snapshot(self.find_task(db, session_id, task_id))
        self.wake.set()
        return result

    @staticmethod
    def start_work(db, task_id, operation, answer):
        db.execute("""UPDATE tasks SET status = 'running', pending = ?, answer = ?,
                      question = NULL, error = NULL, ready_at = 0, revision = revision + 1
                      WHERE task_id = ?""", (operation, answer, task_id))

    def clarify(self, session_id, task_id, body):
        answer, = require_text(body, "answer")
        with self.transaction() as db:
            row = self.find_task(db, session_id, task_id)
            if row["status"] == "cancelled":
                raise Problem(409, "task has been cancelled")
            if row["answer"] is not None and row["answer"] != answer:
                raise Problem(409, "clarification already has a different answer")
            if row["status"] == "need_input" or (row["status"] == "failed" and row["answer"] is not None):
                self.start_work(db, task_id, "clarify", answer)
                row = self.find_task(db, session_id, task_id)
            elif row["answer"] is None:
                raise Problem(409, "task is not waiting for an answer")
            result = snapshot(row)
        self.wake.set()
        return result

    @staticmethod
    def record_report(db, task_id, session_id, kind, detail):
        db.execute("""INSERT INTO reports (report_id, task_id, session_id, kind, detail)
                      VALUES (?, ?, ?, ?, ?) ON CONFLICT(task_id, kind) DO NOTHING""",
                   (uuid4().hex, task_id, session_id, kind, detail))

    def cancel(self, session_id, task_id):
        with self.transaction() as db:
            row = self.find_task(db, session_id, task_id)
            if row["status"] not in {"cancelled", "completed"}:
                # The local cancellation wins at this commit, not at the
                # remote response. Its transport is a separate durable intent.
                db.execute("""UPDATE tasks SET status = 'cancelled', pending = 'cancel',
                              question = NULL, error = NULL, ready_at = 0, revision = revision + 1
                              WHERE task_id = ?""", (task_id,))
                self.record_report(db, task_id, session_id, "cancelled", None)
                row = self.find_task(db, session_id, task_id)
            result = snapshot(row)
        self.wake.set()
        return result

    def session(self, session_id):
        # The two queries read one SQLite snapshot: a result report can't be
        # paired with an older view of the task that published it.
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            tasks = db.execute("SELECT * FROM tasks WHERE session_id = ? ORDER BY task_id",
                               (session_id,)).fetchall()
            rows = db.execute("""SELECT report_id, task_id, kind, detail FROM reports
                                 WHERE session_id = ? AND acknowledged = 0 ORDER BY seq""",
                              (session_id,)).fetchall()
        return {
            "session_id": session_id,
            "tasks": [snapshot(row) for row in tasks],
            "unread_reports": [
                {"report_id": row["report_id"], "task_id": row["task_id"], "kind": row["kind"],
                 "summary": row["detail"] if (row["detail"] or "").strip() else f"Task {row['kind']}",
                 "acked": False}
                for row in rows
            ],
        }

    def ack(self, session_id, report_id):
        with self.transaction() as db:
            row = db.execute("SELECT acknowledged FROM reports WHERE report_id = ? AND session_id = ?",
                             (report_id, session_id)).fetchone()
            if row is None:
                raise Problem(404, "unknown report")
            if not row["acknowledged"]:
                # Only a small receipt stays; never retain a second copy of
                # acknowledged result data or recreate it on replay/recovery.
                db.execute("UPDATE reports SET acknowledged = 1, detail = NULL WHERE report_id = ?",
                           (report_id,))
        return {"report_id": report_id, "status": "acknowledged"}

    def is_live(self, op):
        with closing(self.connect()) as db:
            return db.execute("SELECT 1 FROM tasks WHERE task_id = ? AND revision = ? AND pending = ?",
                              (op.task_id, op.revision, op.pending)).fetchone() is not None

    def execute_pending(self, op):
        # A queued worker may already be obsolete before it reaches this point.
        if not self.is_live(op):
            return
        state, detail = self.worker.call(op)
        if state == "retryable" and op.pending != "cancel":
            # An identical client retry can coalesce with a still-running
            # request before its quick 5xx becomes visible. Try once more
            # using the original payload, but don't retry revoked work.
            if not self.is_live(op):
                return
            state, detail = self.worker.call(op)
            if state == "retryable":
                state = "failed"
        # Never hold the database, the scheduler, or another operation's
        # capacity lock across the worker call. Final publication is a CAS.
        if op.pending == "cancel":
            self.finish_cancel(op, state)
        else:
            self.finish_work(op, state, detail)

    def finish_work(self, op, state, detail):
        with self.transaction() as db:
            changed = db.execute("""UPDATE tasks SET status = ?, pending = NULL, result = ?,
                                    question = ?, error = ?
                                    WHERE task_id = ? AND revision = ? AND pending = ? AND status = 'running'""",
                                 (state, detail if state == "completed" else None,
                                  detail if state == "need_input" else None, detail if state == "failed" else None,
                                  op.task_id, op.revision, op.pending)).rowcount
            if changed:
                self.record_report(db, op.task_id, op.session_id, state, detail)

    def finish_cancel(self, op, state):
        if state == "cancelled":
            pending, ready_at, failures = None, 0, 0
        else:
            # Never undo a local cancellation on a transport failure. Keep a
            # bounded-size intent and retry with capped backoff on its own lane.
            failures = min(op.cancel_failures + 1, 7)
            pending, ready_at = "cancel", time.time() + min(0.05 * 2**failures, 4.0)
        with self.transaction() as db:
            db.execute("""UPDATE tasks SET pending = ?, ready_at = ?, cancel_failures = ?
                          WHERE task_id = ? AND revision = ? AND pending = 'cancel'""",
                       (pending, ready_at, failures, op.task_id, op.revision))

    def pending_ops(self, cancel_lane, limit):
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT task_id, session_id, topic, instruction, answer,
                                        revision, pending, cancel_failures
                                 FROM tasks WHERE pending IS NOT NULL AND (pending = 'cancel') = ?
                                 AND ready_at <= ? ORDER BY ready_at, task_id LIMIT ?""",
                              (cancel_lane, time.time(), limit)).fetchall()
        return [Operation(**dict(row)) for row in rows]

    def dispatch_pending(self):
        # The dispatcher is the sole owner of in-process claims. The same
        # sweep handles fresh admissions and abandoned intents on startup.
        with (ThreadPoolExecutor(WORK_SLOTS, thread_name_prefix="work") as workers,
              ThreadPoolExecutor(CANCEL_SLOTS, thread_name_prefix="cancel") as cancels):
            active_work, active_cancel = {}, {}
            while not self.stop.is_set():
                self.wake.clear()
                try:
                    self.fill_lane(cancels, active_cancel, CANCEL_SLOTS, cancel_lane=True)
                    self.fill_lane(workers, active_work, WORK_SLOTS, cancel_lane=False)
                except sqlite3.Error:
                    logging.exception("could not scan the task outbox")
                self.wake.wait(0.05)

    def fill_lane(self, pool, active, capacity, *, cancel_lane):
        for key, future in tuple(active.items()):
            if future.done():
                del active[key]
                try:
                    future.result()
                except Exception:
                    logging.exception("unsettled subagent operation; leaving its intent pending")
        if len(active) >= capacity:
            return
        for op in self.pending_ops(cancel_lane, capacity):
            if op.key not in active:
                future = pool.submit(self.execute_pending, op)
                active[op.key] = future
                future.add_done_callback(lambda _: self.wake.set())
                if len(active) >= capacity:
                    break


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, payload):
        wire = json.dumps(payload, separators=(",", ":")).encode("ascii")
        self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(wire)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(wire)
        except OSError:
            pass  # A disconnected caller cannot undo a committed transition.

    def send_error(self, code, message=None, explain=None):
        self.reply(code, {"error": message or "invalid HTTP request"})

    def body(self):
        sizes = self.headers.get_all("Content-Length", [])
        if (len(sizes) > 1 or self.headers.get("Transfer-Encoding") is not None
                or (sizes and not (sizes[0].isascii() and sizes[0].isdigit()))):
            raise Problem(400, "invalid body framing")
        size = int(sizes[0]) if sizes else 0
        if size > MAX_BODY:
            raise Problem(413, "request body too large")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise Problem(400, "incomplete body")
        data = json.loads(raw.decode("utf-8")) if size else {}
        if not isinstance(data, dict):
            raise Problem(400, "expected a JSON object")
        return data

    def route(self, path, body):
        runtime = self.server.runtime
        match self.command, path:
            case "GET", ("health",):
                return 200, {"status": "ok"}
            case "POST", ("sessions", session_id, "tasks"):
                result = runtime.submit(session_id, body)
                return (202 if result["status"] == "running" else 200), result
            case "POST", ("sessions", session_id, "tasks", task_id, "clarify"):
                result = runtime.clarify(session_id, task_id, body)
                return (202 if result["status"] == "running" else 200), result
            case "POST", ("sessions", session_id, "tasks", task_id, "cancel"):
                return 200, runtime.cancel(session_id, task_id)
            case "GET", ("sessions", session_id):
                return 200, runtime.session(session_id)
            case "POST", ("sessions", session_id, "reports", report_id, "ack"):
                return 200, runtime.ack(session_id, report_id)
        raise Problem(404, "unknown route")

    def respond(self):
        try:
            segments = urlsplit(self.path).path.removeprefix("/").split("/")
            if not all(segments):
                raise Problem(404, "unknown route")
            path = tuple(unquote(part, errors="strict") for part in segments)
            result = self.route(path, self.body() if self.command == "POST" else None)
        except Problem as exc:
            code, message = exc.args
            result = code, {"error": message}
        except (ValueError, RecursionError):
            result = 400, {"error": "invalid request"}
        except TimeoutError:
            result = 408, {"error": "request timed out"}
        except sqlite3.Error:
            logging.exception("subagent database error")
            result = 503, {"error": "storage unavailable; retry the same request"}
        except OSError:
            return
        self.reply(*result)

    do_GET = do_POST = respond


class RuntimeServer(ThreadingHTTPServer):
    request_queue_size = 128

    def get_request(self):
        client, address = super().get_request()
        client.settimeout(3)
        return client, address


def main():
    parser = argparse.ArgumentParser(description="Durable subagent runtime")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--downstream-url", required=True)
    args = parser.parse_args()
    try:
        worker = Worker(args.downstream_url)
    except ValueError as exc:
        parser.error(str(exc))
    with RuntimeServer((args.host, args.port), Handler) as server:
        runtime = server.runtime = Runtime(args.db, worker)
        try:
            runtime.start()
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            runtime.close()


if __name__ == "__main__":
    main()
