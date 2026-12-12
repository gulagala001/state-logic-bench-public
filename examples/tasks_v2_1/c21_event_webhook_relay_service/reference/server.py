"""Persistent relay: a durable queue, short transactions and bounded delivery workers.

A receiver must deduplicate requests with the same delivery identity. No local
transaction can tell us whether a remote POST committed if its reply was lost.
"""

import argparse
import json
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


class Problem(Exception):
    pass


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class Relay:
    def __init__(self, db_path, downstream_url):
        self.destination = downstream_url.rstrip("/") + "/webhooks/deliver"
        self.db_path = db_path
        self.wake = threading.Event()
        self.stopping = threading.Event()
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tenants (
                    tenant_id TEXT PRIMARY KEY,
                    paused INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS events (
                    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
                    event_id TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    delivery_key TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL,
                    attempt_open INTEGER NOT NULL DEFAULT 0,
                    due REAL NOT NULL,
                    delivery_id TEXT,
                    last_error TEXT,
                    PRIMARY KEY (tenant_id, event_id)
                );
                CREATE INDEX IF NOT EXISTS queued_due ON events(due) WHERE status='queued';
                CREATE UNIQUE INDEX IF NOT EXISTS one_in_flight
                    ON events(tenant_id) WHERE status='delivering';
            """)
            # This is the sole relay process for the DB. An interrupted attempt
            # has no known outcome. Reconcile it using the same key and budget slot.
            db.execute("UPDATE events SET status='queued', due=0 WHERE status='delivering'")

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.db_path, timeout=3, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA wal_autocheckpoint=64")
            yield db

    @contextmanager
    def write(self):
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def snapshot(row):
        public = dict(row)
        for field in ("delivery_key", "attempt_open", "due"):
            del public[field]
        public["payload"] = json.loads(public["payload"])
        return public

    @staticmethod
    def find(db, tenant, event_id):
        row = db.execute("SELECT * FROM events WHERE tenant_id=? AND event_id=?", (tenant, event_id)).fetchone()
        if row is None:
            raise Problem(404, "unknown event")
        return row

    def accept(self, tenant, body):
        event_id, topic = body.get("event_id"), body.get("topic")
        payload = body.get("payload")
        maximum = body.get("max_attempts", 3)
        if not all(isinstance(v, str) and v for v in (event_id, topic)):
            raise Problem(400, "event_id and topic are required")
        if not isinstance(payload, dict) or type(maximum) is not int or not 0 < maximum < 2**63:
            raise Problem(400, "expected an object payload and positive max_attempts")
        payload = encode(payload)
        with self.write() as db:
            db.execute("INSERT OR IGNORE INTO tenants (tenant_id) VALUES (?)", (tenant,))
            inserted = db.execute("""
                INSERT INTO events (tenant_id, event_id, topic, payload, delivery_key, max_attempts, due)
                VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(tenant_id, event_id) DO NOTHING
            """, (tenant, event_id, topic, payload, uuid4().hex, maximum, time.time())).rowcount
            row = self.find(db, tenant, event_id)
            if row["topic"] != topic or row["payload"] != payload:
                raise Problem(409, "event ID already belongs to a different event")
        self.wake.set()
        return (201 if inserted else 200), self.snapshot(row)

    def list_events(self, tenant):
        with self.connect() as db, db:
            db.execute("BEGIN")
            state = db.execute("SELECT paused FROM tenants WHERE tenant_id=?", (tenant,)).fetchone()
            rows = db.execute("SELECT * FROM events WHERE tenant_id=? ORDER BY event_id", (tenant,)).fetchall()
        return {"tenant_id": tenant, "paused": bool(state and state["paused"]),
                "events": [self.snapshot(row) for row in rows]}

    def set_paused(self, tenant, paused):
        with self.write() as db:
            db.execute("""
                INSERT INTO tenants (tenant_id, paused) VALUES (?, ?)
                ON CONFLICT(tenant_id) DO UPDATE SET paused=excluded.paused
            """, (tenant, paused))
        if not paused:
            self.wake.set()
        return {"tenant_id": tenant, "paused": paused}

    def replay(self, tenant, event_id):
        with self.write() as db:
            row = self.find(db, tenant, event_id)
            if row["status"] != "dead_letter":
                raise Problem(409, "only dead-letter events can be replayed")
            db.execute("""
                UPDATE events SET status='queued', attempts=0, due=?, last_error=NULL
                WHERE tenant_id=? AND event_id=?
            """, (time.time(), tenant, event_id))
            row = self.find(db, tenant, event_id)
        self.wake.set()
        return self.snapshot(row)

    def claim(self):
        # Pause and claim are ordered by the DB. Pause does not revoke a POST
        # that's already in flight; it prevents any subsequent claim or retry.
        with self.write() as db:
            row = db.execute("""
                SELECT e.* FROM events e JOIN tenants t USING (tenant_id)
                WHERE e.status='queued' AND e.due<=? AND NOT t.paused
                  AND NOT EXISTS (SELECT 1 FROM events current
                                  WHERE current.tenant_id=e.tenant_id AND current.status='delivering')
                ORDER BY e.due, e.rowid LIMIT 1
            """, (time.time(),)).fetchone()
            if row is None:
                return None
            attempts = row["attempts"] + (not row["attempt_open"])
            db.execute("""
                UPDATE events SET status='delivering', attempts=?, attempt_open=1
                WHERE tenant_id=? AND event_id=?
            """, (attempts, row["tenant_id"], row["event_id"]))
            return dict(row) | {"attempts": attempts}

    def send(self, event):
        body = {key: event[key] for key in ("tenant_id", "event_id", "topic")}
        body.update(payload=json.loads(event["payload"]), idempotency_key=event["delivery_key"])
        request = Request(self.destination, data=encode(body).encode(),
                          headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=4) as response:
            reply = json.loads(response.read(65537))
        receipt = reply.get("delivery_id") if isinstance(reply, dict) else None
        if not isinstance(receipt, str) or not receipt:
            raise ValueError("invalid delivery receipt")
        return receipt

    def deliver(self, event):
        error, receipt, permanent = None, None, False
        try:
            receipt = self.send(event)
        except HTTPError as exc:
            permanent = 400 <= exc.code < 500 and exc.code not in (408, 425, 429)
            error = str(exc)[:512]
            exc.close()
        except (OSError, HTTPException, ValueError, RecursionError) as exc:
            error = f"{type(exc).__name__}: {exc}"[:512]
        attempts = event["attempts"]
        if receipt is not None:
            status = "delivered"
        elif permanent or attempts >= event["max_attempts"]:
            status = "dead_letter"
        else:
            status = "queued"
        due = time.time() + 0.20 * (2 ** min(attempts - 1, 4)) if status == "queued" else 0
        with self.write() as db:
            db.execute("""
                UPDATE events SET status=?, delivery_id=?, last_error=?, due=?, attempt_open=0
                WHERE tenant_id=? AND event_id=?
            """, (status, receipt, error, due, event["tenant_id"], event["event_id"]))

    def run(self):
        # Keep the pool bounded and never queue a claim behind a job in that pool.
        workers = 8
        slots = threading.BoundedSemaphore(workers)

        def finished(future):
            try:
                future.result()
            except Exception:
                logging.exception("delivery worker failed to record its result")
            finally:
                slots.release()
                self.wake.set()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            while not self.stopping.is_set():
                self.wake.clear()
                if slots.acquire(blocking=False):
                    event = self.claim()
                    if event is not None:
                        pool.submit(self.deliver, event).add_done_callback(finished)
                        continue
                    slots.release()
                self.wake.wait(0.05)

    @contextmanager
    def dispatching(self):
        worker = threading.Thread(target=self.run, name="webhook-dispatcher")
        worker.start()
        try:
            yield
        finally:
            self.stopping.set()
            self.wake.set()
            worker.join()

    def dispatch(self, method, path, body):
        match method, path:
            case "GET", ("health",):
                return 200, {"status": "ok"}
            case "POST", ("tenants", tenant, "events"):
                return self.accept(tenant, body)
            case "GET", ("tenants", tenant, "events", event_id):
                with self.connect() as db:
                    return 200, self.snapshot(self.find(db, tenant, event_id))
            case "GET", ("tenants", tenant, "events"):
                return 200, self.list_events(tenant)
            case "POST", ("tenants", tenant, "pause" | "resume" as action):
                return 200, self.set_paused(tenant, action == "pause")
            case "POST", ("tenants", tenant, "events", event_id, "replay"):
                return 200, self.replay(tenant, event_id)
        raise Problem(404, "unknown route")


class Handler(BaseHTTPRequestHandler):
    def body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 <= size <= 1024 * 1024:
            raise Problem(400, "invalid request body size")
        body = json.loads(self.rfile.read(size)) if size else {}
        if not isinstance(body, dict):
            raise Problem(400, "expected a JSON object")
        return body

    def respond(self):
        try:
            segments = urlsplit(self.path).path.removeprefix("/").split("/")
            if not all(segments):
                raise Problem(404, "unknown route")
            path = tuple(map(unquote, segments))
            body = self.body() if self.command == "POST" else None
            status, payload = self.server.relay.dispatch(self.command, path, body)
        except Problem as exc:
            status, message = exc.args
            payload = {"error": message}
        except (ValueError, RecursionError):
            status, payload = 400, {"error": "invalid request"}
        except sqlite3.Error:
            logging.exception("relay database unavailable")
            status, payload = 503, {"error": "relay database unavailable"}
        wire = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)
        except ConnectionError:
            pass

    do_GET = do_POST = respond


class RelayHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64


def main():
    parser = argparse.ArgumentParser(description="Persistent webhook relay")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--downstream-url", required=True)
    args = parser.parse_args()
    relay = Relay(args.db, args.downstream_url)
    with RelayHTTPServer((args.host, args.port), Handler) as server, relay.dispatching():
        server.relay = relay
        server.serve_forever()


if __name__ == "__main__":
    main()
