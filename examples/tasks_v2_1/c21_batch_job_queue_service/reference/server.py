"""Persistent batch job queue with worker leases and a completion outbox."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import math
import sqlite3
import threading
import time
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


CALLBACK_WORKERS = 8
MAINTENANCE_INTERVAL = 0.05


class Problem(Exception):
    pass


def field(body, name, kind):
    value = body.get(name)
    if not isinstance(value, kind) or (kind is str and not value):
        raise Problem(400, f"invalid {name}")
    return value


def duration(body):
    value = body.get("lease_seconds")
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise Problem(400, "invalid lease_seconds")
    return value


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class QueueService:
    def __init__(self, db_path, downstream_url):
        self.db_path = db_path
        self.callback_url = downstream_url.rstrip("/") + "/callbacks/job_done"
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    seq INTEGER PRIMARY KEY,
                    job_id TEXT NOT NULL UNIQUE,
                    queue TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    max_attempts INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    worker TEXT,
                    token TEXT,
                    lease_until REAL,
                    completion_token TEXT,
                    result TEXT,
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS ready_jobs ON jobs(queue, seq)
                    WHERE status = 'queued';
                CREATE INDEX IF NOT EXISTS leased_jobs ON jobs(queue, lease_until)
                    WHERE status = 'leased';
                CREATE INDEX IF NOT EXISTS expiring_jobs ON jobs(lease_until)
                    WHERE status = 'leased';
                CREATE TABLE IF NOT EXISTS outbox (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                    due REAL NOT NULL DEFAULT 0,
                    failures INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS due_callbacks ON outbox(due);
            """)
        self.changed = threading.Event()
        self.stopping = threading.Event()
        self.maintenance = threading.Thread(target=self.maintain, name="queue-maintenance")
        self.maintenance.start()

    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA synchronous = FULL")
        return db

    @contextmanager
    def transaction(self):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def close(self):
        self.stopping.set()
        self.changed.set()
        self.maintenance.join()

    @staticmethod
    def snapshot(row):
        return {
            "job_id": row["job_id"], "queue": row["queue"], "status": row["status"],
            "attempts": row["attempts"], "lease_token": row["token"],
            "result": json.loads(row["result"]) if row["result"] is not None else None,
            "error": row["error"], "payload": json.loads(row["payload"]),
        }

    @staticmethod
    def lookup(db, job_id):
        row = db.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise Problem(404, "unknown job")
        return row

    def enqueue(self, queue, body):
        job_id = field(body, "job_id", str)
        payload = canonical_json(field(body, "payload", dict))
        maximum = body.get("max_attempts", 3)
        if type(maximum) is not int or not 1 <= maximum <= 2**63 - 1:
            raise Problem(400, "invalid max_attempts")
        with self.transaction() as db:
            db.execute("""INSERT INTO jobs(job_id, queue, payload, max_attempts)
                          VALUES (?, ?, ?, ?) ON CONFLICT(job_id) DO NOTHING""",
                       (job_id, queue, payload, maximum))
            row = self.lookup(db, job_id)
            if (row["queue"], row["payload"], row["max_attempts"]) != (queue, payload, maximum):
                raise Problem(409, "job ID already belongs to a different submission")
        return self.snapshot(row)

    def claim(self, queue, body):
        worker = field(body, "worker_id", str)
        seconds = duration(body)
        with self.transaction() as db:
            now = time.time()
            row = db.execute("""SELECT seq FROM jobs WHERE queue = ? AND status = 'queued'
                                ORDER BY seq LIMIT 1""", (queue,)).fetchone()
            expired = db.execute("""SELECT seq FROM jobs WHERE queue = ? AND status = 'leased'
                                    AND lease_until <= ? AND attempts < max_attempts
                                    ORDER BY seq LIMIT 1""", (queue, now)).fetchone()
            if expired is not None and (row is None or expired["seq"] < row["seq"]):
                row = expired
            if row is None:
                return {"job": None}
            db.execute("""UPDATE jobs SET status = 'leased', attempts = attempts + 1,
                          token = ?, lease_until = ?, worker = ?, error = NULL WHERE seq = ?""",
                       (uuid4().hex, time.time() + seconds, worker, row["seq"]))
            row = db.execute("SELECT * FROM jobs WHERE seq = ?", (row["seq"],)).fetchone()
        return self.snapshot(row)

    @staticmethod
    def active_lease(row, token, now):
        if row["status"] != "leased" or row["token"] != token or row["lease_until"] <= now:
            raise Problem(409, "lease is not current")

    @staticmethod
    def record_outcome(db, job_id, status, *, result=None, error=None, completion_token=None):
        db.execute("""UPDATE jobs SET status = ?, result = ?, error = ?, completion_token = ?,
                      token = NULL, lease_until = NULL, worker = NULL WHERE job_id = ?""",
                   (status, result, error, completion_token, job_id))
        db.execute("INSERT INTO outbox(job_id) VALUES (?)", (job_id,))

    def fail_attempt(self, db, row, error):
        if row["attempts"] >= row["max_attempts"]:
            self.record_outcome(db, row["job_id"], "dead_letter", error=error)
        else:
            db.execute("""UPDATE jobs SET status = 'queued', error = ?, token = NULL,
                          lease_until = NULL, worker = NULL WHERE job_id = ?""",
                       (error, row["job_id"]))

    @staticmethod
    def is_expired(row, now):
        return row["status"] == "leased" and row["lease_until"] <= now

    def get_job(self, job_id):
        with closing(self.connect()) as db:
            row = self.lookup(db, job_id)
        if self.is_expired(row, time.time()):
            with self.transaction() as db:
                row = self.lookup(db, job_id)
                if self.is_expired(row, time.time()):
                    self.fail_attempt(db, row, "lease expired")
                    row = self.lookup(db, job_id)
            self.changed.set()
        return self.snapshot(row)

    def update(self, job_id, action, body):
        if action != "cancel":
            token = field(body, "lease_token", str)
        if action == "complete":
            result = canonical_json(field(body, "result", dict))
        elif action == "fail":
            error = field(body, "error", str)
        elif action == "heartbeat":
            seconds = duration(body)
        with self.transaction() as db:
            row = self.lookup(db, job_id)
            now = time.time()
            if action == "cancel":
                db.execute("""UPDATE jobs SET status = 'cancelled', token = NULL,
                              lease_until = NULL, worker = NULL
                              WHERE job_id = ? AND status IN ('leased', 'queued')""", (job_id,))
            elif action == "complete" and row["status"] == "completed":
                if row["completion_token"] == token and row["result"] == result:
                    return self.snapshot(row)
                raise Problem(409, "completion conflicts with recorded outcome")
            else:
                self.active_lease(row, token, now)
                if action == "heartbeat":
                    db.execute("UPDATE jobs SET lease_until = ? WHERE job_id = ?",
                               (max(row["lease_until"], now + seconds), job_id))
                elif action == "complete":
                    self.record_outcome(db, job_id, "completed", result=result, completion_token=token)
                elif action == "fail":
                    self.fail_attempt(db, row, error)
            row = self.lookup(db, job_id)
        if row["status"] in {"completed", "dead_letter"}:
            self.changed.set()
        return self.snapshot(row)

    def reap_expired(self):
        with closing(self.connect()) as db:
            due = db.execute("""SELECT 1 FROM jobs WHERE status = 'leased' AND lease_until <= ?
                                LIMIT 1""", (time.time(),)).fetchone()
        if due:
            with self.transaction() as db:
                rows = db.execute("""SELECT * FROM jobs WHERE status = 'leased' AND lease_until <= ?
                                     ORDER BY lease_until LIMIT 128""", (time.time(),)).fetchall()
                for row in rows:
                    self.fail_attempt(db, row, "lease expired")

    def deliver(self, row):
        payload = {"job_id": row["job_id"], "queue": row["queue"], "status": row["status"],
                   "result": json.loads(row["result"]) if row["result"] is not None else None,
                   "error": row["error"]}
        request = Request(self.callback_url, data=canonical_json(payload).encode(), method="POST",
                          headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=5) as response:
                acknowledged = 200 <= response.status < 300
        except (OSError, HTTPException, ValueError):
            acknowledged = False
        job_id = row["job_id"]
        with self.transaction() as db:
            if acknowledged:
                db.execute("DELETE FROM outbox WHERE job_id = ?", (job_id,))
            else:
                delay = min(60.0, 0.1 * 2**min(row["failures"], 10))
                db.execute("UPDATE outbox SET failures = failures + 1, due = ? WHERE job_id = ?",
                           (time.time() + delay, job_id))

    def schedule_callbacks(self, pool, pending):
        for queue, future in list(pending.items()):
            if future.done():
                del pending[queue]
                if future.exception() is not None:
                    logging.error("Callback worker failed: %s", future.exception())
        if len(pending) == CALLBACK_WORKERS:
            return
        with closing(self.connect()) as db:
            while len(pending) < CALLBACK_WORKERS and not self.stopping.is_set():
                # One in-flight callback per queue; network I/O never holds a DB transaction.
                exclusion = ""
                if pending:
                    exclusion = "AND j.queue NOT IN (" + ",".join("?" for _ in pending) + ")"
                row = db.execute(f"""SELECT j.job_id, j.queue, j.status, j.result, j.error, o.failures
                                    FROM outbox AS o JOIN jobs AS j USING (job_id)
                                    WHERE o.due <= ? {exclusion} ORDER BY o.due, o.rowid LIMIT 1""",
                                 (time.time(), *pending)).fetchone()
                if row is None:
                    break
                future = pool.submit(self.deliver, row)
                pending[row["queue"]] = future
                future.add_done_callback(lambda _: self.changed.set())

    def maintain(self):
        # One service process owns delivery. If a crash loses an ACK, the receiver
        # must deduplicate the same job_id on retransmission.
        pending = {}
        with ThreadPoolExecutor(max_workers=CALLBACK_WORKERS, thread_name_prefix="callback") as pool:
            while not self.stopping.is_set():
                self.changed.clear()
                try:
                    self.reap_expired()
                    self.schedule_callbacks(pool, pending)
                except sqlite3.Error:
                    logging.exception("Queue maintenance failed; will retry")
                self.changed.wait(MAINTENANCE_INTERVAL)

    def dispatch(self, method, path, body):
        match method, path:
            case "GET", ("health",):
                return 200, {"status": "ok"}
            case "POST", ("queues", queue, "jobs"):
                return 201, self.enqueue(queue, body)
            case "POST", ("queues", queue, "claim"):
                return 200, self.claim(queue, body)
            case "GET", ("jobs", job_id):
                return 200, self.get_job(job_id)
            case "POST", ("jobs", job_id, action) if action in {
                "heartbeat", "complete", "fail", "cancel",
            }:
                return 200, self.update(job_id, action, body)
        raise Problem(404, "unknown route")


class QueueHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64


class Handler(BaseHTTPRequestHandler):
    def respond(self):
        try:
            path = tuple(map(unquote, urlsplit(self.path).path.removeprefix("/").split("/")))
            if not all(path):
                raise Problem(404, "unknown route")
            body = {}
            if self.command == "POST":
                size = int(self.headers.get("Content-Length", 0))
                if not 0 <= size <= 1024 * 1024:
                    raise Problem(400, "invalid request body size")
                if size:
                    body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise Problem(400, "expected a JSON object")
            status, payload = self.server.queue.dispatch(self.command, path, body)
        except Problem as exc:
            status, message = exc.args
            payload = {"error": message}
        except (ValueError, OverflowError, RecursionError):
            status, payload = 400, {"error": "invalid request"}
        except sqlite3.Error:
            logging.exception("Queue database request failed")
            status, payload = 503, {"error": "queue storage unavailable"}
        encoded = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except ConnectionError:
            pass

    do_GET = do_POST = respond


def main():
    parser = argparse.ArgumentParser(description="Persistent batch job queue")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="SQLite database path")
    parser.add_argument("--downstream-url", required=True)
    args = parser.parse_args()
    with QueueHTTPServer((args.host, args.port), Handler) as server:
        server.queue = QueueService(args.db, args.downstream_url)
        try:
            server.serve_forever()
        finally:
            server.queue.close()


if __name__ == "__main__":
    main()
