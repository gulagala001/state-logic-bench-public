"""Durable migration runner. One service process owns each local ledger file.

The gateway must deduplicate the exact migration payload across connections and
return the same receipt (including after a commit with a lost reply). A permanent
rejection is definitive for that payload; a transient response only describes the
current request. Without that gateway contract, retrying DDL after a lost reply
cannot guarantee a single effect. Recovery is driven by client retries; a GET
always reports recorded history without advancing migrations.
"""

import argparse
import json
import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from weakref import WeakValueDictionary


MAX_BODY = 60 * 1024
MAX_RECEIPT = 16 * 1024


class Problem(Exception):
    pass


class GatewayFailure(Exception):
    pass


def text(value):
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class Gateway:
    def __init__(self, url):
        self.url = urlsplit(url)
        if (self.url.scheme not in {"http", "https"} or not self.url.hostname
                or self.url.username is not None or self.url.query or self.url.fragment):
            raise ValueError("expected an HTTP(S) gateway base URL")
        self.port = self.url.port
        self.connect = HTTPSConnection if self.url.scheme == "https" else HTTPConnection

    def apply(self, payload):
        wire = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            with closing(self.connect(self.url.hostname, self.port, timeout=1.75)) as conn:
                conn.request("POST", self.url.path.rstrip("/") + "/ddl/apply", wire,
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                raw = response.read(MAX_RECEIPT + 1)
                if len(raw) > MAX_RECEIPT or response.length not in (None, 0):
                    raise ValueError("invalid gateway response length")
                reply = json.loads(raw)
                if not isinstance(reply, dict):
                    raise ValueError("expected a gateway reply object")
                if response.status == 422 and text(reply.get("error")):
                    raise GatewayFailure(422, reply["error"])
                if response.status == 500 and text(reply.get("error")):
                    raise GatewayFailure(503, reply["error"])
                if 200 <= response.status < 300 and text(reply.get("receipt")):
                    return reply["receipt"]
                raise ValueError("unexpected gateway reply")
        except (OSError, HTTPException, ValueError, RecursionError) as exc:
            raise GatewayFailure(502, "gateway outcome unknown; retry the same migration") from exc


class Runner:
    def __init__(self, db_path, downstream_url):
        self.db_path = db_path
        self.gateway = Gateway(downstream_url)
        self.directory_guard = threading.Lock()
        self.target_locks = WeakValueDictionary()
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode = WAL").fetchone()
            db.execute("""
                CREATE TABLE IF NOT EXISTS migrations (
                    database_name TEXT NOT NULL,
                    version INTEGER NOT NULL CHECK (version > 0),
                    checksum TEXT NOT NULL,
                    script TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'unknown', 'failed', 'applied')),
                    receipt TEXT,
                    error TEXT,
                    CHECK ((status = 'applied') = (receipt IS NOT NULL)),
                    PRIMARY KEY (database_name, version)
                ) WITHOUT ROWID
            """)

    def connect(self):
        db = sqlite3.connect(self.db_path, isolation_level=None, timeout=1.0)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous = FULL")
        except BaseException:
            db.close()
            raise
        return db

    @contextmanager
    def target_guard(self, database):
        # Owners and waiters keep the same lock alive; unrelated targets do
        # not contend except very briefly when looking up their lock.
        with self.directory_guard:
            lock = self.target_locks.get(database)
            if lock is None:
                lock = self.target_locks[database] = threading.Lock()
        with lock:
            yield

    @staticmethod
    def snapshot(row):
        return {field: row[field] for field in ("version", "checksum", "status", "receipt", "error")
                if row[field] is not None}

    @staticmethod
    def record(db, database, version, outcome, *, receipt=None, error=None):
        db.execute("UPDATE migrations SET status = ?, receipt = ?, error = ? "
                   "WHERE database_name = ? AND version = ?",
                   (outcome, receipt, error, database, version))

    def execute(self, db, database, row):
        version = row["version"]
        # Commit intent before network I/O. No transaction spans the call.
        # On restart, unknown can mean either side of the gateway commit.
        self.record(db, database, version, "unknown")
        try:
            payload = {field: row[field] for field in ("version", "checksum", "script")}
            receipt = self.gateway.apply(dict(payload, database=database))
        except GatewayFailure as exc:
            code, error = exc.args
            if code == 422:
                outcome = "failed"
            elif code == 503 and row["status"] != "unknown":
                outcome = "pending"
            else:
                outcome = "unknown"  # A later outage doesn't resolve a lost reply.
            self.record(db, database, version, outcome, error=error)
            return code
        self.record(db, database, version, "applied", receipt=receipt)
        return 200

    @staticmethod
    def read(db, database, version):
        return db.execute("SELECT * FROM migrations WHERE database_name = ? AND version = ?",
                          (database, version)).fetchone()

    def submit(self, database, data):
        version, checksum, script = (data.get(field) for field in ("version", "checksum", "script"))
        if not (type(version) is int and 0 < version < 2**63 and text(checksum) and text(script)):
            raise Problem(400, "expected a positive integer version, checksum, and script")
        wire = json.dumps(dict(database=database, version=version, checksum=checksum, script=script),
                          ensure_ascii=False).encode("utf-8")
        if len(wire) > MAX_BODY:
            raise Problem(400, "migration payload is too large")
        with self.target_guard(database), closing(self.connect()) as db:
            row = self.read(db, database, version)
            created = row is None
            if created:
                latest = db.execute("SELECT version, status FROM migrations WHERE database_name = ? "
                                    "ORDER BY version DESC LIMIT 1", (database,)).fetchone()
                if latest is not None and version <= latest["version"]:
                    raise Problem(409, "version predates a registered migration")
                if latest is not None and latest["status"] != "applied":
                    raise Problem(409, "an earlier migration has not applied")
                db.execute("INSERT INTO migrations (database_name, version, checksum, script, status) "
                           "VALUES (?, ?, ?, ?, 'pending')", (database, version, checksum, script))
                row = self.read(db, database, version)
            elif row["status"] == "applied":
                if row["checksum"] != checksum:
                    raise Problem(409, "checksum drift for an applied version")
                return 200, self.snapshot(row)
            elif (row["checksum"], row["script"]) != (checksum, script):
                if row["status"] != "failed":
                    raise Problem(409, "registered migration has a different payload")
                # Only a definitive rejection permits replacing the script.
                if row["checksum"] == checksum:
                    raise Problem(409, "a corrected script needs a new checksum")
                db.execute("UPDATE migrations SET checksum = ?, script = ?, status = 'pending', error = NULL "
                           "WHERE database_name = ? AND version = ?", (checksum, script, database, version))
                row = self.read(db, database, version)
            code = self.execute(db, database, row)
            return 201 if created and code == 200 else code, self.snapshot(self.read(db, database, version))

    def handle(self, method, path, data):
        match method, path:
            case "GET", ("health",):
                return 200, {"status": "ok"}
            case "GET", ("databases", database, "migrations"):
                with closing(self.connect()) as db:
                    rows = db.execute("SELECT version, checksum, status, receipt, error FROM migrations "
                                      "WHERE database_name = ? ORDER BY version", (database,)).fetchall()
                return 200, dict(database=database, migrations=[self.snapshot(row) for row in rows])
            case "POST", ("databases", database, "migrations"):
                return self.submit(database, data)
        raise Problem(404, "unknown route")


class Server(ThreadingHTTPServer):
    request_queue_size = 64

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(5)
        return sock, addr


class Handler(BaseHTTPRequestHandler):
    def body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= MAX_BODY:
            raise Problem(400, "invalid request body size")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise Problem(400, "incomplete request body")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise Problem(400, "expected a JSON object")
        return data

    def respond(self):
        try:
            segments = urlsplit(self.path).path.removeprefix("/").split("/")
            if not all(segments):
                raise Problem(404, "unknown route")
            path = tuple(unquote(segment, errors="strict") for segment in segments)
            if len(path) > 1 and not text(path[1]):
                raise Problem(400, "empty database name")
            data = self.body() if self.command == "POST" else None
            status, payload = self.server.runner.handle(self.command, path, data)
        except Problem as exc:
            status, error = exc.args
            payload = {"error": error}
        except (ValueError, RecursionError):
            status, payload = 400, {"error": "invalid request"}
        except sqlite3.Error:
            status, payload = 503, {"error": "migration storage unavailable; retry"}
        except OSError:
            return
        encoded = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except OSError:
            pass

    do_GET = do_POST = respond


def main():
    parser = argparse.ArgumentParser(description="Durable schema migration runner")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="SQLite migration ledger")
    parser.add_argument("--downstream-url", default=os.environ.get("SLB_DOWNSTREAM_URL"))
    args = parser.parse_args()
    if not args.downstream_url:
        parser.error("set --downstream-url or SLB_DOWNSTREAM_URL")
    service = Runner(args.db, args.downstream_url)
    with Server((args.host, args.port), Handler) as server:
        server.runner = service
        server.serve_forever()


if __name__ == "__main__":
    main()
