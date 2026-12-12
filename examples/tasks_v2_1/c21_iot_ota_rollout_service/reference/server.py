"""Durable firmware rollouts, one service process per SQLite database.

The database owns each dispatch intent before any network I/O. The gateway
owns deduplication: a lost reply can be resolved only by repeating the same
operation identity, not by guessing whether the device flashed.
"""

import argparse
import json
import logging
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from uuid import uuid4


class Problem(Exception):
    pass


def text(value):
    return isinstance(value, str) and bool(value.strip())


def plan(body):
    fields = ("rollout_id", "fleet_id", "firmware_version", "device_ids", "failure_threshold")
    rollout_id, fleet_id, version, devices, threshold = (body.get(key) for key in fields)
    if not (all(map(text, (rollout_id, fleet_id, version)))
            and isinstance(devices, list) and devices and all(map(text, devices))
            and len(devices) == len(set(devices))
            and type(threshold) is int and 0 <= threshold <= 2**63 - 1):
        raise Problem(400, "expected rollout ID, fleet, version, unique devices and a failure allowance")
    for value in (rollout_id, fleet_id, version, *devices):
        value.encode("utf-8")  # Reject unpaired surrogates at the API boundary.
    return {key: body[key] for key in fields}


WORKERS = 8
TERMINAL = {"completed", "cancelled"}


class Rollouts:
    def __init__(self, db_path, downstream):
        self.db_path = db_path
        gateway = urlsplit(downstream)
        if gateway.scheme not in {"http", "https"} or not gateway.hostname or gateway.query or gateway.fragment:
            raise ValueError("expected an HTTP(S) gateway base URL")
        self.gateway = gateway
        self.endpoint = gateway.path.rstrip("/") + "/firmware/install"
        self.wake = threading.Event()
        self.stop = threading.Event()
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL").fetchone()
            db.executescript("""
                CREATE TABLE IF NOT EXISTS rollouts (
                    rollout_id TEXT PRIMARY KEY NOT NULL,
                    fleet_id TEXT NOT NULL,
                    firmware_version TEXT NOT NULL,
                    failure_threshold INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    pause_reason TEXT,
                    failure_count INTEGER NOT NULL DEFAULT 0,
                    stage_baseline INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS devices (
                    rollout_id TEXT NOT NULL REFERENCES rollouts(rollout_id),
                    device_id TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    dispatch_key TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'pending',
                    install_id TEXT,
                    error TEXT,
                    retry_at REAL NOT NULL DEFAULT 0,
                    retries INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (rollout_id, device_id),
                    UNIQUE (rollout_id, position)
                );
                CREATE INDEX IF NOT EXISTS remaining_devices
                    ON devices (rollout_id, position)
                    WHERE status IN ('pending', 'in_flight');
                CREATE UNIQUE INDEX IF NOT EXISTS one_install_in_flight
                    ON devices (rollout_id) WHERE status = 'in_flight';
            """)

    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=2, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
        except BaseException:
            db.close()
            raise
        return db

    @contextmanager
    def transaction(self, *, write):
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with db:
                yield db

    @staticmethod
    def rollout(db, rollout_id):
        row = db.execute("SELECT * FROM rollouts WHERE rollout_id=?", (rollout_id,)).fetchone()
        if row is None:
            raise Problem(404, "unknown rollout")
        return row

    @classmethod
    def snapshot(cls, db, rollout_id):
        row = cls.rollout(db, rollout_id)
        result = {k: row[k] for k in ("rollout_id", "fleet_id", "firmware_version",
                                       "failure_threshold", "status", "failure_count")}
        devices = db.execute("""
            SELECT device_id, status, install_id, error FROM devices
            WHERE rollout_id=? ORDER BY position
        """, (rollout_id,))
        result["devices"] = {device["device_id"]: {k: device[k] for k in ("status", "install_id", "error")}
                             for device in devices}
        result["device_ids"] = list(result["devices"])
        if row["pause_reason"]:
            result["pause_reason"] = row["pause_reason"]
        return result

    def create(self, body):
        spec = plan(body)
        rollout_id = spec["rollout_id"]
        with self.transaction(write=True) as db:
            fields = ("rollout_id", "fleet_id", "firmware_version", "failure_threshold")
            created = db.execute("""
                INSERT INTO rollouts (rollout_id, fleet_id, firmware_version, failure_threshold)
                VALUES (?, ?, ?, ?) ON CONFLICT (rollout_id) DO NOTHING
            """, tuple(spec[k] for k in fields)).rowcount == 1
            if created:
                db.executemany("""
                    INSERT INTO devices (rollout_id, device_id, position, dispatch_key) VALUES (?, ?, ?, ?)
                """, ((rollout_id, key, i, uuid4().hex) for i, key in enumerate(spec["device_ids"])))
            row = self.snapshot(db, rollout_id)
            if any(row[key] != value for key, value in spec.items()):
                raise Problem(409, "rollout ID already has a different plan")
        self.wake.set()
        return (201 if created else 200), row

    def control(self, rollout_id, action):
        with self.transaction(write=True) as db:
            row = self.rollout(db, rollout_id)
            status = row["status"]
            if action == "pause" and status == "active":
                db.execute("UPDATE rollouts SET status='paused', pause_reason='manual' WHERE rollout_id=?",
                           (rollout_id,))
            elif action == "resume" and status == "paused":
                # Only acknowledging a circuit break opens a fresh stage. A
                # manual pause/resume can't erase failures from the current one.
                db.execute("""
                    UPDATE rollouts SET status='active', pause_reason=NULL,
                    stage_baseline=CASE WHEN pause_reason='failure_threshold' THEN failure_count
                                        ELSE stage_baseline END
                    WHERE rollout_id=?
                """, (rollout_id,))
            elif action == "cancel" and status not in TERMINAL | {"cancelling"}:
                db.execute("""
                    UPDATE devices SET status='cancelled', error=NULL WHERE rollout_id=? AND status='pending'
                """, (rollout_id,))
                db.execute("""
                    UPDATE rollouts SET status=CASE WHEN EXISTS (
                        SELECT 1 FROM devices WHERE rollout_id=? AND status='in_flight'
                    ) THEN 'cancelling' ELSE 'cancelled' END,
                    pause_reason=NULL WHERE rollout_id=?
                """, (rollout_id, rollout_id))
            snapshot = self.snapshot(db, rollout_id)
        self.wake.set()
        return 200, snapshot

    def claim(self, rollout_id):
        with self.transaction(write=True) as db:
            row = self.rollout(db, rollout_id)
            device = db.execute("""
                SELECT * FROM devices WHERE rollout_id=? AND status IN ('in_flight', 'pending')
                ORDER BY position LIMIT 1
            """, (rollout_id,)).fetchone()
            if device is None or device["retry_at"] > time.time():
                return None
            if device["status"] == "pending":
                if row["status"] != "active":
                    return None
                db.execute("UPDATE devices SET status='in_flight' WHERE rollout_id=? AND device_id=?",
                           (rollout_id, device["device_id"]))
            return dict(row), dict(device)

    def install(self, payload):
        connection = HTTPSConnection if self.gateway.scheme == "https" else HTTPConnection
        try:
            with closing(connection(self.gateway.hostname, self.gateway.port, timeout=4)) as conn:
                conn.request("POST", self.endpoint, json.dumps(payload), {"Content-Type": "application/json"})
                response = conn.getresponse()
                if response.status == 422:
                    return "failed", None, "install rejected by gateway"
                if response.status == 503:
                    return "unavailable", None, "gateway could not start the install"
                if 200 <= response.status < 300:
                    raw = response.read(65_537)
                    if len(raw) > 65_536:
                        raise ValueError("gateway reply too large")
                    receipt = json.loads(raw)["install_id"]
                    if not text(receipt):
                        raise ValueError("invalid install receipt")
                    receipt.encode("utf-8")
                    return "succeeded", receipt, None
        except (OSError, HTTPException, ValueError, KeyError, TypeError, RecursionError):
            pass
        return "unknown", None, "no definitive reply from gateway"

    def settle(self, rollout_id, device, outcome):
        kind, receipt, error = outcome
        key = device["device_id"]
        with self.transaction(write=True) as db:
            row = self.rollout(db, rollout_id)
            status = row["status"]
            if kind in {"unavailable", "unknown"}:
                # A 503 on a first attempt has no effect, but a later outage
                # cannot disprove an earlier uncertain attempt.
                if kind == "unavailable" and device["status"] == "pending":
                    retry_state = "cancelled" if status == "cancelling" else "pending"
                else:
                    retry_state = "in_flight"
                retries = min(device["retries"] + 1, 6)
                db.execute("""
                    UPDATE devices SET status=?, error=?, retries=?, retry_at=?
                    WHERE rollout_id=? AND device_id=?
                """, (retry_state, error if retry_state != "cancelled" else None, retries,
                       time.time() + 0.1 * 2**(retries - 1), rollout_id, key))
                if retry_state == "cancelled":
                    db.execute("UPDATE rollouts SET status='cancelled' WHERE rollout_id=?", (rollout_id,))
                return

            db.execute("""
                UPDATE devices SET status=?, install_id=?, error=?, retry_at=0
                WHERE rollout_id=? AND device_id=?
            """, (kind, receipt, error, rollout_id, key))
            failures = row["failure_count"] + (kind == "failed")
            reason = row["pause_reason"]
            pending = db.execute("""
                SELECT 1 FROM devices WHERE rollout_id=? AND status='pending' LIMIT 1
            """, (rollout_id,)).fetchone()
            if status == "cancelling":
                status, reason = "cancelled", None
            elif not pending:
                status, reason = "completed", None
            elif failures - row["stage_baseline"] > row["failure_threshold"]:
                status, reason = "paused", "failure_threshold"
            db.execute("UPDATE rollouts SET status=?, pause_reason=?, failure_count=? WHERE rollout_id=?",
                       (status, reason, failures, rollout_id))

    def step(self, rollout_id):
        claimed = self.claim(rollout_id)
        if claimed is None:
            return
        row, device = claimed
        payload = {key: row[key] for key in ("rollout_id", "fleet_id", "firmware_version")}
        payload.update(device_id=device["device_id"], idempotency_key=device["dispatch_key"])
        self.settle(rollout_id, device, self.install(payload))

    def ready(self):
        # Consider only each rollout's first unfinished device, so a backoff
        # on that device doesn't dispatch later devices out of order.
        with closing(self.connect()) as db:
            return [row[0] for row in db.execute("""
                SELECT r.rollout_id FROM rollouts AS r
                JOIN devices AS d ON d.rollout_id=r.rollout_id AND d.position=(
                    SELECT position FROM devices WHERE rollout_id=r.rollout_id
                    AND status IN ('pending', 'in_flight') ORDER BY position LIMIT 1
                )
                WHERE (r.status='active' OR d.status='in_flight') AND d.retry_at<=?
                ORDER BY r.rowid
            """, (time.time(),))]

    def run(self):
        with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="firmware") as pool:
            jobs = {}
            while not self.stop.is_set():
                self.wake.clear()
                for rollout_id, job in list(jobs.items()):
                    if job.done():
                        del jobs[rollout_id]
                        try:
                            job.result()
                        except Exception:
                            logging.exception("Install worker failed for rollout %r", rollout_id)
                if len(jobs) < WORKERS:
                    try:
                        for rollout_id in self.ready():
                            if rollout_id not in jobs:
                                job = jobs[rollout_id] = pool.submit(self.step, rollout_id)
                                job.add_done_callback(lambda _: self.wake.set())
                            if len(jobs) == WORKERS:
                                break
                    except sqlite3.Error:
                        logging.exception("Unable to schedule firmware work")
                self.wake.wait(0.1)

    @contextmanager
    def workers(self):
        scheduler = threading.Thread(target=self.run, name="rollout-scheduler")
        scheduler.start()
        try:
            yield
        finally:
            self.stop.set()
            self.wake.set()
            scheduler.join()

    def dispatch(self, method, path, body):
        match method, path:
            case "GET", ("health",):
                return 200, {"status": "ok"}
            case "POST", ("rollouts",):
                return self.create(body)
            case "GET", ("rollouts", rollout_id):
                with self.transaction(write=False) as db:
                    return 200, self.snapshot(db, rollout_id)
            case "POST", ("rollouts", rollout_id, "pause" | "resume" | "cancel" as action):
                return self.control(rollout_id, action)
        raise Problem(404, "unknown route")


class Server(ThreadingHTTPServer):
    request_queue_size = 64

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(5)
        return sock, address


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
            path = tuple(unquote(segment, errors="strict") for segment in segments)
            body = self.body() if self.command == "POST" else None
            status, payload = self.server.rollouts.dispatch(self.command, path, body)
        except Problem as exc:
            status, message = exc.args
            payload = {"error": message}
        except (ValueError, RecursionError):
            status, payload = 400, {"error": "invalid request"}
        except sqlite3.Error:
            logging.exception("Rollout database request failed")
            status, payload = 503, {"error": "rollout storage unavailable"}
        except OSError:
            return
        wire = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)
        except OSError:
            pass

    do_GET = do_POST = respond


def main():
    parser = argparse.ArgumentParser(description="Persistent fleet firmware rollout service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True)
    downstream = os.environ.get("SLB_DOWNSTREAM_URL")
    parser.add_argument("--downstream-url", default=downstream, required=not downstream)
    args = parser.parse_args()
    rollouts = Rollouts(args.db, args.downstream_url)
    with Server((args.host, args.port), Handler) as server, rollouts.workers():
        server.rollouts = rollouts
        server.serve_forever()


if __name__ == "__main__":
    main()
