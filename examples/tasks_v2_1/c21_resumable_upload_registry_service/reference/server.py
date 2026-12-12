"""Durable resumable uploads; one service process owns the SQLite database.

An upload in `publishing` has verified, immutable bytes and a persisted intent
whose gateway outcome may be unknown. Finalize retries PUT to the original
resource; only a valid receipt completes publication. A 503 clears intent only
if there was no unresolved earlier attempt. DELETE never calls the gateway.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sqlite3
import threading
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4
from weakref import WeakValueDictionary


MAX_REQUEST_BYTES = 2 * 1024 * 1024  # JSON, including base64, as in the prototype
MAX_RECEIPT_BYTES = 64 * 1024
MAX_SQLITE_INT = 2**63 - 1
DECIMAL = re.compile(r"[0-9]+")
SHA256 = re.compile(r"[0-9a-fA-F]{64}")


class Problem(Exception):
    pass


class GatewayFailure(Exception):
    pass


def uint(value):
    return type(value) is int and 0 <= value <= MAX_SQLITE_INT


def json_object(raw):
    def nonfinite(token):
        raise ValueError(f"not a JSON value: {token}")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON member")
            result[key] = value
        return result

    body = json.loads(raw.decode("utf-8"), parse_constant=nonfinite, object_pairs_hook=unique)
    if not isinstance(body, dict):
        raise ValueError("expected a JSON object")
    return body


class Gateway:
    def __init__(self, downstream_url):
        self.url = urlsplit(downstream_url)
        if (self.url.scheme not in {"http", "https"} or not self.url.hostname
                or self.url.username is not None or self.url.query or self.url.fragment):
            raise ValueError("expected an HTTP(S) gateway base URL")
        self.port = self.url.port
        self.connect = HTTPSConnection if self.url.scheme == "https" else HTTPConnection

    def publish(self, row, chunks):
        target = self.url.path.rstrip("/") + "/objects/" + quote(row["upload_id"], safe="")
        try:
            with closing(self.connect(self.url.hostname, self.port, timeout=1.75)) as conn:
                conn.request("PUT", target, chunks, {
                    "Content-Length": str(row["size"]),
                    "Content-Type": "application/octet-stream",
                    "X-Artifact-SHA256": row["sha256"],
                })
                with conn.getresponse() as response:
                    if response.status == 503:
                        raise GatewayFailure(503, "object store unavailable for this attempt")
                    if not 200 <= response.status < 300:
                        raise ValueError("unexpected gateway status")
                    lengths = response.headers.get_all("Content-Length", [])
                    encodings = response.headers.get_all("Transfer-Encoding", [])
                    if (len(lengths) > 1 or (lengths and not DECIMAL.fullmatch(lengths[0].strip(" \t")))
                            or (encodings and (lengths or not response.chunked or len(encodings) > 1))):
                        raise ValueError("invalid receipt framing")
                    raw = response.read(MAX_RECEIPT_BYTES + 1)
                    if len(raw) > MAX_RECEIPT_BYTES or response.length not in (None, 0):
                        raise ValueError("invalid receipt length")
                    receipt = json_object(raw).get("object_id")
                    if not isinstance(receipt, str) or not receipt.strip():
                        raise ValueError("missing object receipt")
                    receipt.encode("utf-8")  # Reject isolated surrogates before SQLite text binding.
                    return receipt
        except (OSError, HTTPException, ValueError, RecursionError) as exc:
            raise GatewayFailure(502, "object store outcome unknown; retry finalize") from exc


@contextmanager
def write_transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


class Uploads:
    def __init__(self, db_path, downstream_url):
        self.db_path = db_path
        self.gateway = Gateway(downstream_url)
        self.lock_directory_guard = threading.Lock()
        self.upload_locks = WeakValueDictionary()
        with closing(self.connect()) as db:
            if db.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
                raise RuntimeError("upload database must support WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS uploads (
                    upload_id TEXT PRIMARY KEY NOT NULL,
                    size INTEGER NOT NULL CHECK (size >= 0),
                    sha256 TEXT NOT NULL,
                    offset INTEGER NOT NULL DEFAULT 0 CHECK (offset BETWEEN 0 AND size),
                    status TEXT NOT NULL DEFAULT 'open'
                        CHECK (status IN ('open', 'publishing', 'published', 'aborted')),
                    object_id TEXT,
                    CHECK (status NOT IN ('publishing', 'published') OR offset = size),
                    CHECK ((status = 'published') = (object_id IS NOT NULL))
                );
                CREATE TABLE IF NOT EXISTS chunks (
                    upload_id TEXT NOT NULL REFERENCES uploads(upload_id),
                    offset INTEGER NOT NULL CHECK (offset >= 0),
                    data BLOB NOT NULL CHECK (length(data) > 0),
                    PRIMARY KEY (upload_id, offset)
                ) WITHOUT ROWID;
            """)

    def connect(self):
        db = sqlite3.connect(self.db_path, isolation_level=None, timeout=1.0)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous = FULL")
            db.execute("PRAGMA foreign_keys = ON")
        except BaseException:
            db.close()
            raise
        return db

    @contextmanager
    def upload_guard(self, upload_id):
        # Waiters and the owner hold a strong reference; the directory itself
        # doesn't retain a lock for every ID ever seen.
        with self.lock_directory_guard:
            lock = self.upload_locks.get(upload_id)
            if lock is None:
                lock = self.upload_locks[upload_id] = threading.Lock()
        with lock:
            yield

    @staticmethod
    def load(db, upload_id):
        row = db.execute("SELECT * FROM uploads WHERE upload_id = ?", (upload_id,)).fetchone()
        if row is None:
            raise Problem(404, "unknown upload")
        return dict(row)

    @staticmethod
    def snapshot(row):
        return {key: value for key, value in row.items() if key != "object_id" or value is not None}

    def create(self, body):
        size, checksum = body.get("size"), body.get("sha256")
        if not (uint(size) and isinstance(checksum, str) and SHA256.fullmatch(checksum)):
            raise Problem(400, "expected nonnegative size and a SHA-256 hex digest")
        checksum = checksum.lower()
        with closing(self.connect()) as db:
            while True:
                upload_id = uuid4().hex
                inserted = db.execute("""
                    INSERT INTO uploads (upload_id, size, sha256) VALUES (?, ?, ?)
                    ON CONFLICT(upload_id) DO NOTHING
                """, (upload_id, size, checksum)).rowcount
                if inserted:
                    return 201, self.snapshot(self.load(db, upload_id))

    @staticmethod
    def chunk_at(db, upload_id, offset):
        with closing(db.execute("SELECT data FROM chunks WHERE upload_id = ? AND offset = ?",
                                (upload_id, offset))) as cursor:
            row = cursor.fetchone()
            return row["data"] if row is not None else None

    def append(self, db, row, body):
        if row["status"] in {"published", "aborted"}:
            raise Problem(409, "upload is closed")
        offset, encoded = body.get("offset"), body.get("chunk")
        if not (uint(offset) and isinstance(encoded, str)):
            raise Problem(400, "expected nonnegative offset and base64 chunk")
        try:
            chunk = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise Problem(400, "invalid base64 chunk") from exc
        if not chunk or base64.b64encode(chunk).decode("ascii") != encoded:
            raise Problem(400, "expected a nonempty standard base64 chunk")

        upload_id = row["upload_id"]
        if offset < row["offset"] and self.chunk_at(db, upload_id, offset) == chunk:
            return self.snapshot(row)
        if row["status"] != "open":
            raise Problem(409, "upload is publishing")
        if offset != row["offset"]:
            raise Problem(409, "gap or conflicting chunk retry")
        end = offset + len(chunk)
        if end > row["size"]:
            raise Problem(409, "chunk exceeds declared size")
        with write_transaction(db):
            db.execute("INSERT INTO chunks (upload_id, offset, data) VALUES (?, ?, ?)",
                       (upload_id, offset, chunk))
            db.execute("UPDATE uploads SET offset = ? WHERE upload_id = ?", (end, upload_id))
        row["offset"] = end
        return self.snapshot(row)

    def iter_chunks(self, db, row):
        # The upload guard ensures stability. Close each cursor before yielding
        # so a slow network peer holds neither a write lock nor a WAL snapshot.
        offset = 0
        while offset < row["size"]:
            chunk = self.chunk_at(db, row["upload_id"], offset)
            if not chunk or offset + len(chunk) > row["size"]:
                raise sqlite3.DatabaseError("staged chunk layout is inconsistent")
            yield chunk
            offset += len(chunk)

    @staticmethod
    def settle(db, row, status, object_id=None):
        upload_id = row["upload_id"]
        with write_transaction(db):
            db.execute("UPDATE uploads SET status = ?, object_id = ? WHERE upload_id = ?",
                       (status, object_id, upload_id))
            db.execute("DELETE FROM chunks WHERE upload_id = ?", (upload_id,))
        row.update(status=status, object_id=object_id)

    def finalize(self, db, row):
        if row["status"] == "published":
            return self.snapshot(row)
        if row["status"] == "aborted":
            raise Problem(409, "upload was abandoned")
        if row["offset"] != row["size"]:
            raise Problem(409, "upload is incomplete")
        digest = hashlib.sha256()
        for chunk in self.iter_chunks(db, row):
            digest.update(chunk)
        if digest.hexdigest() != row["sha256"]:
            raise Problem(409, "staged bytes do not match the declared SHA-256")

        was_publishing = row["status"] == "publishing"
        if not was_publishing:
            # Autocommit persists the intent before the request can be sent.
            db.execute("UPDATE uploads SET status = 'publishing' WHERE upload_id = ?",
                       (row["upload_id"],))
        try:
            receipt = self.gateway.publish(row, self.iter_chunks(db, row))
        except GatewayFailure as exc:
            code, message = exc.args
            if code == 503 and not was_publishing:
                db.execute("UPDATE uploads SET status = 'open' WHERE upload_id = ?",
                           (row["upload_id"],))
            raise Problem(code, message) from exc
        self.settle(db, row, "published", receipt)
        return self.snapshot(row)

    def abort(self, db, row):
        if row["status"] not in {"open", "aborted"}:
            raise Problem(409, "upload is published or its publish outcome is unresolved")
        if row["status"] == "open":
            self.settle(db, row, "aborted")
        return self.snapshot(row)

    def handle(self, method, path, body):
        match method, path:
            case "GET", ("health",):
                return 200, {"status": "ok"}
            case "POST", ("uploads",):
                return self.create(body)
            case "GET", ("uploads", upload_id):
                with closing(self.connect()) as db:
                    return 200, self.snapshot(self.load(db, upload_id))
            case "PATCH" | "DELETE", ("uploads", upload_id):
                with self.upload_guard(upload_id), closing(self.connect()) as db:
                    row = self.load(db, upload_id)
                    return 200, self.append(db, row, body) if method == "PATCH" else self.abort(db, row)
            case "POST", ("uploads", upload_id, "finalize"):
                if body:
                    raise Problem(400, "finalize takes no arguments")
                with self.upload_guard(upload_id), closing(self.connect()) as db:
                    return 200, self.finalize(db, self.load(db, upload_id))
        raise Problem(404, "unknown route")


class Server(ThreadingHTTPServer):
    request_queue_size = 64

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(5)
        return sock, address


class Handler(BaseHTTPRequestHandler):
    def body(self):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") or len(lengths) > 1:
            raise Problem(400, "unsupported request framing")
        length = lengths[0].strip(" \t") if lengths else "0"
        if not DECIMAL.fullmatch(length):
            raise Problem(400, "invalid Content-Length")
        length = int(length)
        if length > MAX_REQUEST_BYTES:
            raise Problem(413, "request body too large")
        if self.command not in {"POST", "PATCH"} and length:
            raise Problem(400, "request body not allowed")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise Problem(400, "incomplete request body")
        return json_object(raw) if length else {}

    def respond(self):
        try:
            segments = urlsplit(self.path).path.removeprefix("/").split("/")
            if not all(segments):
                raise Problem(404, "unknown route")
            path = tuple(unquote(segment, errors="strict") for segment in segments)
            status, payload = self.server.uploads.handle(self.command, path, self.body())
        except Problem as exc:
            status, message = exc.args
            payload = {"error": message}
        except (ValueError, RecursionError):
            status, payload = 400, {"error": "invalid request"}
        except sqlite3.Error as exc:
            self.log_error("upload storage error: %s", exc)
            status, payload = 503, {"error": "could not access upload storage; retry"}
        except OSError:
            return  # Incomplete request from a timed-out or disconnected client.
        wire = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)
        except OSError:
            pass  # A lost public reply does not undo accepted work.

    do_GET = do_POST = do_PATCH = do_DELETE = respond


def main():
    parser = argparse.ArgumentParser(description="Durable resumable artifact upload service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="SQLite database path")
    parser.add_argument("--downstream-url", default=os.environ.get("SLB_DOWNSTREAM_URL"))
    args = parser.parse_args()
    if not args.downstream_url:
        parser.error("provide --downstream-url or SLB_DOWNSTREAM_URL")
    try:
        uploads = Uploads(args.db, args.downstream_url)
    except ValueError as exc:
        parser.error(str(exc))
    with Server((args.host, args.port), Handler) as server:
        server.uploads = uploads
        server.serve_forever()


if __name__ == "__main__":
    main()
