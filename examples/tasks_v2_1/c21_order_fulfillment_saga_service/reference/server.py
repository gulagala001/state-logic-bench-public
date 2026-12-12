"""SQLite-backed order fulfillment, with one service process owning the database.

The gateway deduplicates each operation by order_id. A valid receipt acknowledges
that logical operation, and a permanent 422 definitively rejects it. A 500
rejects only the current attempt: it cannot settle an earlier lost reply. A
missing or malformed reply does not establish whether the action committed.
There is no lookup-only endpoint, so even cancellation must replay an unresolved
action with its original ID. If that resolves to a shipment, fulfillment wins.

Only client mutations advance the saga. A retry can finish interrupted forward
work or cleanup; GET reads the last committed snapshot without calling the gateway.
"""

import argparse
import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from weakref import WeakValueDictionary


ACTIONS = {
    "reserve": ("/inventory/reserve", "sku", "qty"),
    "charge": ("/payments/charge", "amount_cents"),
    "dispatch": ("/shipping/dispatch", "sku", "qty"),
    "refund": ("/payments/refund", "amount_cents"),
    "release": ("/inventory/release", "sku", "qty"),
}
FORWARD = ("reserve", "charge", "dispatch")
COMPENSATIONS = (("charge", "refund"), ("reserve", "release"))
TERMINAL = {"fulfilled", "failed", "cancelled"}
ORDER_FIELDS = ("order_id", "sku", "qty", "amount_cents")
MAX_REQUEST_BYTES = 1024 * 1024
MAX_REPLY_BYTES = 64 * 1024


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


def quantity(value):
    return type(value) is int and 0 < value < 2**63


class Gateway:
    def __init__(self, downstream_url):
        self.url = urlsplit(downstream_url)
        if (self.url.scheme not in {"http", "https"} or not self.url.hostname
                or self.url.username is not None or self.url.query or self.url.fragment):
            raise ValueError("expected an HTTP(S) gateway base URL")
        self.port = self.url.port
        self.connect = HTTPSConnection if self.url.scheme == "https" else HTTPConnection

    def call(self, action, order):
        route, *fields = ACTIONS[action]
        payload = {field: order[field] for field in ("order_id", *fields)}
        try:
            with closing(self.connect(self.url.hostname, self.port, timeout=1.75)) as conn:
                conn.request("POST", self.url.path.rstrip("/") + route,
                             json.dumps(payload).encode("utf-8"),
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                raw = response.read(MAX_REPLY_BYTES + 1)
                if len(raw) > MAX_REPLY_BYTES or (response.length is not None and response.length):
                    raise ValueError("invalid gateway reply length")
                reply = json.loads(raw)
                if not isinstance(reply, dict):
                    raise ValueError("expected a gateway reply object")
                if response.status in {422, 500} and text(reply.get("error")):
                    code = 422 if response.status == 422 else 503
                    raise GatewayFailure(code, f"{action}: {reply['error']}")
                receipt = reply.get(f"{action}_id")
                if 200 <= response.status < 300 and text(receipt):
                    return receipt
                raise ValueError("unexpected gateway reply")
        except (OSError, HTTPException, ValueError, RecursionError) as exc:
            raise GatewayFailure(502, f"{action}: gateway outcome unknown") from exc


class Fulfillment:
    def __init__(self, db_path, downstream_url):
        self.db_path = db_path
        self.gateway = Gateway(downstream_url)
        self.lock_directory_guard = threading.Lock()
        self.order_locks = WeakValueDictionary()
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode = WAL").fetchone()
            db.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY NOT NULL,
                    sku TEXT NOT NULL,
                    qty INTEGER NOT NULL CHECK (qty > 0),
                    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'cancelling', 'rolling_back',
                                          'fulfilled', 'cancelled', 'failed')),
                    inflight TEXT CHECK (inflight IN ('reserve', 'charge', 'dispatch', 'refund', 'release')),
                    reserve_id TEXT,
                    charge_id TEXT,
                    dispatch_id TEXT,
                    refund_id TEXT,
                    release_id TEXT,
                    failure TEXT,
                    error TEXT
                )
            """)

    def connect(self):
        # Autocommit: each write is durable before control reaches a gateway
        # call. No SQL cursor or transaction is held across network I/O.
        db = sqlite3.connect(self.db_path, isolation_level=None, timeout=1.0)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous = FULL")
        except BaseException:
            db.close()
            raise
        return db

    @contextmanager
    def order_guard(self, order_id):
        # The registry mutex only protects lookup/creation. Waiters and the
        # current owner keep this order's lock alive until the last one leaves.
        with self.lock_directory_guard:
            lock = self.order_locks.get(order_id)
            if lock is None:
                lock = self.order_locks[order_id] = threading.Lock()
        with lock:
            yield

    @staticmethod
    def load(db, order_id):
        row = db.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def save(db, order, **changes):
        # Column names here come only from internal state transitions.
        fields = ", ".join(f"{name} = ?" for name in changes)
        db.execute(f"UPDATE orders SET {fields} WHERE order_id = ?",
                   (*changes.values(), order["order_id"]))
        order.update(changes)

    @staticmethod
    def snapshot(order):
        result = {field: order[field] for field in (*ORDER_FIELDS, "status")}
        # History, not net effects: a refunded charge still happened.
        result["steps"] = {action: order[f"{action}_id"] is not None for action in ACTIONS}
        if order["error"] is not None:
            result["error"] = order["error"]
        return result

    def attempt(self, db, order, action):
        """Attempt one unacknowledged action. Return None on receipt, else HTTP code."""
        uncertain = order["inflight"] == action
        if not uncertain:
            if order["inflight"] is not None:
                raise RuntimeError("cannot advance while another action is unresolved")
            self.save(db, order, inflight=action)
        try:
            receipt = self.gateway.call(action, order)
        except GatewayFailure as exc:
            code, error = exc.args
            changes = {"error": error}
            if code == 422 or (code == 503 and not uncertain):
                changes["inflight"] = None
            if code == 422 and order["status"] == "pending":
                # Record the failure decision atomically with clearing intent:
                # a crash here must not resurrect forward work.
                changes.update(status="rolling_back", failure=error)
            self.save(db, order, **changes)
            return code
        changes = {f"{action}_id": receipt, "inflight": None, "error": None}
        if action == "dispatch":
            changes["status"] = "fulfilled"
        self.save(db, order, **changes)
        return None

    def cleanup(self, db, order):
        # Cancellation may begin with a crashed/timed-out forward attempt.
        # Resolve just that action, not any remaining planned forward work.
        action = order["inflight"]
        if action in FORWARD:
            code = self.attempt(db, order, action)
            if code is not None and code != 422:
                return code
            if order["status"] == "fulfilled":
                return 200  # Dispatch won; never refund or release it.

        for completed, undo in COMPENSATIONS:
            if order[f"{completed}_id"] is not None and order[f"{undo}_id"] is None:
                code = self.attempt(db, order, undo)
                if code is not None:
                    # A rejected undo cannot make cleanup terminal. Retry may
                    # be needed after the gateway/operator fixes the problem.
                    return 503 if code == 422 else code
        failed = order["status"] == "rolling_back"
        self.save(db, order, status="failed" if failed else "cancelled", error=order["failure"])
        return 200

    def advance(self, db, order, created):
        if order["status"] in TERMINAL:
            return 200
        if order["status"] != "pending":
            return self.cleanup(db, order)
        for action in FORWARD:
            if order[f"{action}_id"] is not None:
                continue
            code = self.attempt(db, order, action)
            if code == 422:
                cleanup_code = self.cleanup(db, order)
                return 422 if cleanup_code == 200 else cleanup_code
            if code is not None:
                return code
        return 201 if created else 200

    def submit(self, data):
        order_id, sku, qty, amount = (data.get(field) for field in ORDER_FIELDS)
        if not (text(order_id) and text(sku) and quantity(qty) and quantity(amount)):
            raise Problem(400, "expected order_id, sku, positive qty and positive amount_cents")
        with self.order_guard(order_id), closing(self.connect()) as db:
            order = self.load(db, order_id)
            created = order is None
            if created:
                db.execute("INSERT INTO orders (order_id, sku, qty, amount_cents) VALUES (?, ?, ?, ?)",
                           (order_id, sku, qty, amount))
                order = self.load(db, order_id)
            elif (order["sku"], order["qty"], order["amount_cents"]) != (sku, qty, amount):
                raise Problem(409, "order ID already has a different payload")
            status = self.advance(db, order, created)
            return status, self.snapshot(order)

    def cancel(self, order_id):
        with self.order_guard(order_id), closing(self.connect()) as db:
            order = self.load(db, order_id)
            if order is None:
                raise Problem(404, "unknown order")
            if order["status"] == "pending":
                self.save(db, order, status="cancelling")
            code = 200 if order["status"] in TERMINAL else self.cleanup(db, order)
            if order["status"] == "fulfilled":
                raise Problem(409, "order has already shipped")
            return code, self.snapshot(order)

    def handle(self, method, path, data):
        match method, path:
            case "GET", ("health",):
                return 200, {"status": "ok"}
            case "GET", ("orders", order_id):
                with closing(self.connect()) as db:
                    order = self.load(db, order_id)
                if order is None:
                    raise Problem(404, "unknown order")
                return 200, self.snapshot(order)
            case "POST", ("orders",):
                return self.submit(data)
            case "POST", ("orders", order_id, "cancel"):
                return self.cancel(order_id)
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
        if not 0 <= size <= MAX_REQUEST_BYTES:
            raise Problem(400, "invalid request body size")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise Problem(400, "incomplete request body")
        data = json.loads(raw) if size else {}
        if not isinstance(data, dict):
            raise Problem(400, "expected a JSON object")
        return data

    def respond(self):
        try:
            segments = urlsplit(self.path).path.removeprefix("/").split("/")
            if not all(segments):
                raise Problem(404, "unknown route")
            path = tuple(unquote(segment, errors="strict") for segment in segments)
            data = self.body() if self.command == "POST" else None
            status, payload = self.server.fulfillment.handle(self.command, path, data)
        except Problem as exc:
            status, error = exc.args
            payload = {"error": error}
        except (ValueError, RecursionError):
            status, payload = 400, {"error": "invalid request"}
        except sqlite3.Error:
            status, payload = 503, {"error": "could not access order storage; retry"}
        except OSError:
            return  # The client disconnected while sending the request.
        encoded = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except OSError:
            pass  # A lost public reply does not roll back committed work.

    do_GET = do_POST = respond


def main():
    parser = argparse.ArgumentParser(description="Durable order fulfillment service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="SQLite database path")
    parser.add_argument("--downstream-url", required=True)
    args = parser.parse_args()
    service = Fulfillment(args.db, args.downstream_url)
    with Server((args.host, args.port), Handler) as server:
        server.fulfillment = service
        server.serve_forever()


if __name__ == "__main__":
    main()
