"""Persistent notification inbox and push outbox (one process per database).

Only a committed notification can be sent. Until a successful gateway reply is
recorded, the same push remains pending, even if the gateway already took it.
The gateway's idempotency key, not the absence of a reply, resolves that gap.
"""

import argparse
import http.client
import json
import logging
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from uuid import uuid4


FIELDS = ("notification_id", "channel", "priority", "message")
MAX_BODY = 32_768
PUSH_TIMEOUT = 1.5
PUSH_WORKERS = 8

SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS notifications (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    notification_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('normal', 'high')),
    message TEXT NOT NULL,
    individually_read INTEGER NOT NULL DEFAULT 0,
    push_status TEXT NOT NULL CHECK (push_status IN ('pending', 'sent', 'suppressed')),
    delivery_key TEXT UNIQUE,
    next_attempt REAL NOT NULL DEFAULT 0,
    backoff_step INTEGER NOT NULL DEFAULT 0,
    UNIQUE (user_id, notification_id),
    CHECK ((push_status = 'suppressed') = (delivery_key IS NULL))
);
CREATE INDEX IF NOT EXISTS inbox_order ON notifications(user_id, seq DESC);
CREATE INDEX IF NOT EXISTS due_pushes ON notifications(next_attempt, seq)
    WHERE push_status = 'pending';
CREATE TABLE IF NOT EXISTS read_progress (
    user_id TEXT PRIMARY KEY NOT NULL,
    read_through INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS mutes (
    user_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    PRIMARY KEY (user_id, channel)
);
COMMIT;
"""


class Problem(Exception):
    pass


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def view(row, read_through):
    result = {field: row[field] for field in (*FIELDS, "seq", "push_status")}
    result["read"] = bool(row["individually_read"] or row["seq"] <= read_through)
    return result


class Gateway:
    def __init__(self, url):
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.query or parsed.fragment):
            raise ValueError("expected an HTTP(S) downstream base URL")
        self.connection = (http.client.HTTPSConnection if parsed.scheme == "https"
                           else http.client.HTTPConnection)
        self.host, self.port = parsed.hostname, parsed.port
        self.path = parsed.path.rstrip("/") + "/push/send"

    def send(self, item):
        payload = {field: item[field] for field in (*FIELDS, "user_id")}
        payload["idempotency_key"] = item["delivery_key"]
        try:
            with closing(self.connection(self.host, self.port, timeout=PUSH_TIMEOUT)) as conn:
                conn.request("POST", self.path, encode(payload), {"Content-Type": "application/json"})
                reply = conn.getresponse()
                if not 200 <= reply.status < 300:
                    return False
                raw = reply.read(MAX_BODY + 1)
                if len(raw) > MAX_BODY:
                    return False
                receipt = json.loads(raw)
                return isinstance(receipt, dict) and bool(receipt.get("push_id"))
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            return False


class Inbox:
    def __init__(self, db_path, gateway):
        self.db_path = db_path
        self.gateway = gateway
        self.wake = threading.Event()
        self.stopping = threading.Event()

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.db_path, timeout=2, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            yield db

    @contextmanager
    def write(self):
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def watermark(db, user):
        row = db.execute("SELECT read_through FROM read_progress WHERE user_id=?", (user,)).fetchone()
        return row["read_through"] if row else 0

    @staticmethod
    def find(db, user, notification_id):
        return db.execute("SELECT * FROM notifications WHERE user_id=? AND notification_id=?",
                          (user, notification_id)).fetchone()

    def accept(self, user, body):
        values = tuple(body.get(field) for field in FIELDS)
        if any(not isinstance(value, str) or not value for value in values):
            raise Problem(400, "expected notification ID, channel, priority and message")
        for value in values:
            value.encode("utf-8")  # Reject unpaired surrogates before writing to SQLite.
        notification_id, channel, priority, _ = values
        if priority not in {"normal", "high"}:
            raise Problem(400, "unknown priority")

        with self.write() as db:
            row = self.find(db, user, notification_id)
            created = row is None
            if created:
                # Muting and accepting are serialized in SQLite. Eligibility is
                # chosen once, never on replay or in the delivery worker.
                muted = db.execute("SELECT 1 FROM mutes WHERE user_id=? AND channel=?",
                                   (user, channel)).fetchone() is not None
                eligible = priority == "high" and not muted
                db.execute("""INSERT INTO notifications
                              (user_id, notification_id, channel, priority, message, push_status, delivery_key)
                              VALUES (?, ?, ?, ?, ?, ?, ?)""",
                           (user, *values, "pending" if eligible else "suppressed",
                            uuid4().hex if eligible else None))
                row = self.find(db, user, notification_id)
            elif tuple(row[field] for field in FIELDS) != values:
                raise Problem(409, "notification ID already in use")
            result = view(row, self.watermark(db, user))
        if created and row["push_status"] == "pending":
            self.wake.set()  # Delivery can only see the intent after its commit.
        return (201 if created else 200), result

    def list_inbox(self, user):
        with self.connect() as db, db:
            db.execute("BEGIN")  # Watermark and notifications are one device snapshot.
            through = self.watermark(db, user)
            rows = db.execute("SELECT * FROM notifications WHERE user_id=? ORDER BY seq DESC",
                              (user,)).fetchall()
        return {"user_id": user, "cursor": rows[0]["seq"] if rows else 0, "read_through": through,
                "notifications": [view(row, through) for row in rows]}

    def read_one(self, user, notification_id):
        with self.write() as db:
            db.execute("""UPDATE notifications SET individually_read=1
                          WHERE user_id=? AND notification_id=? AND individually_read=0""",
                       (user, notification_id))
            row = self.find(db, user, notification_id)
            if row is None:
                raise Problem(404, "unknown notification")
            return view(row, self.watermark(db, user))

    def read_all(self, user, body):
        through = body.get("through")
        if type(through) is not int or through < 0:
            raise Problem(400, "through must be a nonnegative cursor")
        with self.write() as db:
            latest, = db.execute("SELECT COALESCE(MAX(seq), 0) FROM notifications WHERE user_id=?",
                                 (user,)).fetchone()
            previous = self.watermark(db, user)
            # Clamp against this user's accepted prefix while admissions are
            # excluded; even an invented future cursor cannot clear new work.
            through = max(previous, min(through, latest))
            if through > previous:
                db.execute("""INSERT INTO read_progress (user_id, read_through) VALUES (?, ?)
                              ON CONFLICT(user_id) DO UPDATE SET read_through=excluded.read_through""",
                           (user, through))
        return {"read_through": through}

    @staticmethod
    def muted_channels(db, user):
        rows = db.execute("SELECT channel FROM mutes WHERE user_id=? ORDER BY channel", (user,))
        return {"user_id": user, "muted_channels": [row["channel"] for row in rows]}

    def list_mutes(self, user):
        with self.connect() as db:
            return self.muted_channels(db, user)

    def set_mute(self, user, channel, body):
        muted = body.get("muted")
        if type(muted) is not bool:
            raise Problem(400, "muted must be true or false")
        with self.write() as db:
            if muted:
                db.execute("INSERT INTO mutes VALUES (?, ?) ON CONFLICT(user_id, channel) DO NOTHING",
                           (user, channel))
            else:
                db.execute("DELETE FROM mutes WHERE user_id=? AND channel=?", (user, channel))
            return self.muted_channels(db, user)

    def next_push(self, active_users):
        # Only this dispatcher claims work. Claiming doesn't change SQLite:
        # a process death drops the volatile claim but leaves the pending row.
        exclude = ""
        if active_users:
            exclude = "AND user_id NOT IN (" + ",".join("?" for _ in active_users) + ")"
        with self.connect() as db:
            return db.execute(f"""SELECT * FROM notifications WHERE push_status='pending'
                                  AND next_attempt<=? {exclude}
                                  ORDER BY next_attempt, seq LIMIT 1""",
                              (time.time(), *active_users)).fetchone()

    def record_delivery(self, item, sent):
        with self.connect() as db:
            if sent:
                db.execute("""UPDATE notifications SET push_status='sent', next_attempt=0, backoff_step=0
                              WHERE seq=? AND push_status='pending'""", (item["seq"],))
            else:
                step = item["backoff_step"]
                db.execute("""UPDATE notifications SET next_attempt=?, backoff_step=?
                              WHERE seq=? AND push_status='pending'""",
                           (time.time() + 0.1 * 2**step, min(step + 1, 5), item["seq"]))

    def deliver_pending(self):
        # One in-flight call per user leaves capacity for other users. The
        # executor receives at most one job per slot; there is no RAM backlog.
        with ThreadPoolExecutor(max_workers=PUSH_WORKERS, thread_name_prefix="push") as pool:
            active = {}
            while not self.stopping.is_set():
                self.wake.clear()
                try:
                    for user, (item, future) in tuple(active.items()):
                        if future.done():
                            # If SQLite is briefly unavailable, keep the result
                            # and retry recording it, not the gateway call.
                            self.record_delivery(item, future.result())
                            del active[user]
                    while len(active) < PUSH_WORKERS and not self.stopping.is_set():
                        item = self.next_push(active.keys())
                        if item is None:
                            break
                        future = pool.submit(self.gateway.send, item)
                        active[item["user_id"]] = item, future
                        future.add_done_callback(lambda _: self.wake.set())
                except sqlite3.Error:
                    logging.exception("could not process pending pushes")
                self.wake.wait(0.1)

    @contextmanager
    def dispatching(self):
        # Keep WAL open between requests. On startup the ordinary pending scan
        # also recovers in-flight work abandoned by a killed process. Sent and
        # suppressed rows cannot be selected by that scan.
        with self.connect() as keeper:
            if keeper.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("the inbox database must support WAL")
            keeper.executescript(SCHEMA)
            thread = threading.Thread(target=self.deliver_pending, name="push-outbox")
            thread.start()
            try:
                yield
            finally:
                self.stopping.set()
                self.wake.set()
                thread.join()

    def dispatch(self, method, path, body):
        match method, path:
            case "GET", ("health",):
                return 200, {"status": "ok"}
            case "GET", ("users", user, "inbox"):
                return 200, self.list_inbox(user)
            case "POST", ("users", user, "inbox"):
                return self.accept(user, body)
            case "POST", ("users", user, "inbox", "read-all"):
                return 200, self.read_all(user, body)
            case "POST", ("users", user, "inbox", notification_id, "read"):
                return 200, self.read_one(user, notification_id)
            case "POST", ("users", user, "mutes", channel):
                return 200, self.set_mute(user, channel, body)
            case "GET", ("users", user, "mutes"):
                return 200, self.list_mutes(user)
        raise Problem(404, "unknown route")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def body(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) > 1 or self.headers.get("Transfer-Encoding") is not None
                or (lengths and not (lengths[0].isascii() and lengths[0].isdigit()))):
            raise Problem(400, "invalid body framing")
        size = int(lengths[0]) if lengths else 0
        if size > MAX_BODY:
            raise Problem(413, "request body too large")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise Problem(400, "incomplete body")
        data = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(data, dict):
            raise Problem(400, "expected a JSON object")
        return data

    def respond(self):
        try:
            segments = urlsplit(self.path).path.strip("/").split("/")
            if not all(segments):
                raise Problem(404, "unknown route")
            path = tuple(unquote(part, errors="strict") for part in segments)
            body = self.body() if self.command == "POST" else None
            status, payload = self.server.inbox.dispatch(self.command, path, body)
        except Problem as exc:
            status, message = exc.args
            payload = {"error": message}
        except (ValueError, RecursionError):
            status, payload = 400, {"error": "invalid request"}
        except TimeoutError:
            status, payload = 408, {"error": "request timed out"}
        except sqlite3.Error:
            logging.exception("inbox storage unavailable")
            status, payload = 503, {"error": "storage unavailable; retry the same request"}
        except OSError:
            return
        wire = encode(payload)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)
        except OSError:
            pass  # Losing a client connection can't undo a committed change.

    do_GET = do_POST = respond


class InboxServer(ThreadingHTTPServer):
    request_queue_size = 128

    def get_request(self):
        client, address = super().get_request()
        client.settimeout(3)
        return client, address


def main():
    parser = argparse.ArgumentParser(description="Persistent notification inbox")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--downstream-url", default=os.environ.get("SLB_DOWNSTREAM_URL"))
    args = parser.parse_args()
    if not args.downstream_url:
        parser.error("set --downstream-url or SLB_DOWNSTREAM_URL")
    try:
        gateway = Gateway(args.downstream_url)
    except ValueError as exc:
        parser.error(str(exc))
    inbox = Inbox(args.db, gateway)
    with InboxServer((args.host, args.port), Handler) as server, inbox.dispatching():
        server.inbox = inbox
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
