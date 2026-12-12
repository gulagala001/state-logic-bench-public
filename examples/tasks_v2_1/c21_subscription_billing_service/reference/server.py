"""Durable, replay-safe subscription billing."""

import argparse
import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


PLANS = ("starter", "pro", "enterprise")


class Problem(Exception):
    pass


def text(data, field):
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise Problem(400, f"expected text for {field}")
    value.encode("utf-8")
    return value


def cents(data, field, minimum=0):
    value = data.get(field)
    if type(value) is not int or not minimum <= value <= 2**63 - 1:
        raise Problem(400, f"invalid {field}")
    return value


def plan(data, field):
    value = text(data, field)
    if value not in PLANS:
        raise Problem(400, "unknown plan")
    return value


SCHEMA = """
CREATE TABLE IF NOT EXISTS subscriptions (
    subscription_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    plan TEXT NOT NULL,
    price_cents INTEGER NOT NULL,
    signup TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    cycle INTEGER NOT NULL DEFAULT 1,
    current_invoice_id TEXT
);
CREATE TABLE IF NOT EXISTS operations (
    subscription_id TEXT NOT NULL REFERENCES subscriptions(subscription_id),
    kind TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    request TEXT NOT NULL,
    payment TEXT,
    state TEXT NOT NULL DEFAULT 'pending',
    result TEXT,
    PRIMARY KEY (subscription_id, kind, operation_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_operation
    ON operations(subscription_id) WHERE state = 'pending';
"""


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def operation_request(kind, data):
    oid = text(data, {"bill": "invoice_id", "upgrade": "upgrade_id", "cancel": "cancel_id"}[kind])
    if kind == "bill":
        return oid, {"amount_cents": cents(data, "amount_cents", 1)}
    if kind == "upgrade":
        return oid, dict(new_plan=plan(data, "new_plan"), new_price_cents=cents(data, "new_price_cents"),
                         proration_cents=cents(data, "proration_cents"))
    invoice = None if data.get("refund_invoice_id") is None else text(data, "refund_invoice_id")
    return oid, {"refund_invoice_id": invoice}


class Billing:
    def __init__(self, db_path, downstream_url):
        self.db_path = db_path
        self.downstream_url = downstream_url.rstrip("/")
        self.lock_guard = threading.Lock()
        self.locks = {}
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def transaction(self, *, write=False):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @contextmanager
    def serialize(self, sid):
        # The registry guard never waits for an individual subscription lock.
        with self.lock_guard:
            entry = self.locks.setdefault(sid, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self.lock_guard:
                entry[1] -= 1
                if not entry[1]:
                    del self.locks[sid]

    def payment(self, action, payload):
        request = Request(f"{self.downstream_url}/billing/{action}",
                          data=encode(payload).encode(), headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=5) as reply:
                receipt = json.load(reply)[f"{action}_id"]
                if not isinstance(receipt, str) or not receipt:
                    raise ValueError("missing payment receipt")
                return receipt
        except HTTPError as exc:
            exc.close()
            if action == "charge" and exc.code == 402:
                return None  # Explicit decline, not an uncertain outcome.
            raise Problem(503, "gateway did not confirm payment; retry this request") from exc
        except (OSError, HTTPException, ValueError, KeyError, TypeError, RecursionError) as exc:
            raise Problem(503, "gateway did not confirm payment; retry this request") from exc

    def subscription(self, db, sid):
        sub = db.execute("SELECT * FROM subscriptions WHERE subscription_id = ?", (sid,)).fetchone()
        if sub is None:
            raise Problem(404, "unknown subscription")
        return sub

    def snapshot(self, db, sid):
        sub = dict(self.subscription(db, sid))
        del sub["signup"], sub["current_invoice_id"]
        sub.update(invoices=[], refunds=[])
        for row in db.execute("""
            SELECT kind, result FROM operations
            WHERE subscription_id = ? AND state = 'committed' AND result IS NOT NULL
              AND kind IN ('bill', 'cancel') ORDER BY rowid
        """, (sid,)):
            sub["invoices" if row["kind"] == "bill" else "refunds"].append(json.loads(row["result"]))
        return sub

    def read(self, sid):
        with self.transaction() as db:
            return self.snapshot(db, sid)

    def create(self, data):
        sid = text(data, "subscription_id")
        args = (text(data, "account_id"), plan(data, "plan"), cents(data, "price_cents"))
        with self.transaction(write=True) as db:
            db.execute("""
                INSERT INTO subscriptions (subscription_id, account_id, plan, price_cents, signup)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(subscription_id) DO NOTHING
            """, (sid, *args, encode(args)))
            if self.subscription(db, sid)["signup"] != encode(args):
                raise Problem(409, "subscription ID already used for a different signup")
        return self.read(sid)

    def prepare(self, db, sub, kind, oid, data):
        sid = sub["subscription_id"]
        if kind in {"bill", "upgrade"} and sub["status"] == "cancelled":
            raise Problem(409, "cannot bill or upgrade a cancelled subscription")
        payload = dict(subscription_id=sid, account_id=sub["account_id"], idempotency_key=uuid4().hex)
        if kind == "bill":
            return dict(payload, invoice_id=oid, amount_cents=data["amount_cents"])
        if kind == "upgrade":
            if (PLANS.index(data["new_plan"]) <= PLANS.index(sub["plan"])
                    or data["new_price_cents"] < sub["price_cents"]):
                raise Problem(409, "requested plan is not an upgrade")
            if data["proration_cents"]:
                return dict(payload, upgrade_id=oid, amount_cents=data["proration_cents"])
            return None
        if sub["status"] == "cancelled":
            raise Problem(409, "already cancelled; cannot issue another refund")
        invoice_id = data["refund_invoice_id"]
        if invoice_id is None:
            return None
        if invoice_id != sub["current_invoice_id"]:
            raise Problem(409, "only the current cycle's paid invoice can be refunded")
        row = db.execute("""
            SELECT result FROM operations WHERE subscription_id = ? AND kind = 'bill'
            AND operation_id = ? AND state = 'committed'
        """, (sid, invoice_id)).fetchone()
        invoice = json.loads(row["result"])
        return dict(payload, cancel_id=oid, invoice_id=invoice_id,
                    amount_cents=invoice["amount_cents"], charge_id=invoice["charge_id"])

    def reserve(self, key, data):
        sid, kind, oid = key
        with self.transaction(write=True) as db:
            sub = self.subscription(db, sid)
            row = db.execute("""
                SELECT request, payment, state FROM operations
                WHERE subscription_id = ? AND kind = ? AND operation_id = ?
            """, key).fetchone()
            if row is not None:
                if row["request"] != encode(data):
                    raise Problem(409, "operation ID already used for a different request")
                return row["state"], json.loads(row["payment"])
            if db.execute("SELECT 1 FROM operations WHERE subscription_id = ? AND state = 'pending'",
                          (sid,)).fetchone():
                raise Problem(409, "retry the pending billing operation first")
            payment = self.prepare(db, sub, kind, oid, data)
            db.execute("""
                INSERT INTO operations (subscription_id, kind, operation_id, request, payment)
                VALUES (?, ?, ?, ?, ?)
            """, (*key, encode(data), encode(payment)))
            return "pending", payment

    def settle(self, key, data, payment, receipt):
        sid, kind, oid = key
        result = None
        state = "committed"
        with self.transaction(write=True) as db:
            if payment is not None and receipt is None:
                state = "declined"
                db.execute("UPDATE subscriptions SET status = 'past_due' WHERE subscription_id = ?", (sid,))
            elif kind == "bill":
                sub = self.subscription(db, sid)
                cycle = sub["cycle"] + int(sub["current_invoice_id"] is not None)
                result = dict(invoice_id=oid, amount_cents=data["amount_cents"], charge_id=receipt,
                              cycle=cycle, status="paid")
                db.execute("""
                    UPDATE subscriptions SET status = 'active', cycle = ?, current_invoice_id = ?
                    WHERE subscription_id = ?
                """, (cycle, oid, sid))
            elif kind == "upgrade":
                db.execute("UPDATE subscriptions SET plan = ?, price_cents = ? WHERE subscription_id = ?",
                           (data["new_plan"], data["new_price_cents"], sid))
                if payment is not None:
                    result = dict(charge_id=receipt, amount_cents=payment["amount_cents"])
            else:
                db.execute("UPDATE subscriptions SET status = 'cancelled' WHERE subscription_id = ?", (sid,))
                if payment is not None:
                    result = dict(refund_id=receipt, invoice_id=payment["invoice_id"], cancel_id=oid,
                                  amount_cents=payment["amount_cents"])
            db.execute("""
                UPDATE operations SET state = ?, result = ?
                WHERE subscription_id = ? AND kind = ? AND operation_id = ?
            """, (state, encode(result) if result is not None else None, *key))
        return state

    def operate(self, sid, kind, body):
        oid, data = operation_request(kind, body)
        key = (sid, kind, oid)
        with self.serialize(sid):
            state, payment = self.reserve(key, data)
            if state == "pending":
                # Nothing in SQLite stays locked while the gateway is in flight.
                # A lost reply leaves the exact same outgoing request to replay.
                action = "refund" if kind == "cancel" else "charge"
                receipt = self.payment(action, payment) if payment is not None else None
                state = self.settle(key, data, payment, receipt)
            if state == "declined":
                raise Problem(402, "payment declined")
            return self.read(sid)

    def dispatch(self, method, path, body):
        match method, path:
            case "GET", ("health",):
                return 200, {"status": "ok"}
            case "POST", ("subscriptions",):
                return 201, self.create(body)
            case "GET", ("subscriptions", sid):
                return 200, self.read(sid)
            case "POST", ("subscriptions", sid, ("bill" | "upgrade" | "cancel") as action):
                return 200, self.operate(sid, action, body)
        raise Problem(404, "unknown route")


class Server(ThreadingHTTPServer):
    request_queue_size = 64


class Handler(BaseHTTPRequestHandler):
    def respond(self):
        try:
            path = tuple(map(unquote, urlsplit(self.path).path.removeprefix("/").split("/")))
            body = {}
            if self.command == "POST":
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 65536:
                    raise Problem(400, "invalid request body size")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise Problem(400, "expected JSON object")
            status, payload = self.server.billing.dispatch(self.command, path, body)
        except Problem as exc:
            status, message = exc.args
            payload = {"error": message}
        except sqlite3.Error:
            self.log_error("could not access billing storage")
            status, payload = 503, {"error": "billing storage is unavailable"}
        except (ValueError, RecursionError):
            status, payload = 400, {"error": "invalid request"}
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


def main():
    parser = argparse.ArgumentParser(description="Local subscription billing service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--downstream-url", required=True)
    args = parser.parse_args()
    billing = Billing(args.db, args.downstream_url)
    with Server((args.host, args.port), Handler) as server:
        server.billing = billing
        server.serve_forever()


if __name__ == "__main__":
    main()
