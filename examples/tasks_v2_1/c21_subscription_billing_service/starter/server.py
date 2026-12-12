"""Single-user prototype for subscription billing."""

import argparse
import json
import threading
from copy import deepcopy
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
    return value


def cents(data, field, minimum=0):
    value = data.get(field)
    if type(value) is not int or value < minimum:
        raise Problem(400, f"invalid {field}")
    return value


def plan(data, field):
    value = text(data, field)
    if value not in PLANS:
        raise Problem(400, "unknown plan")
    return value


class Billing:
    def __init__(self, downstream_url):
        self.downstream_url = downstream_url.rstrip("/")
        self.subscriptions = {}
        self.lock = threading.Lock()

    def payment(self, action, sub, **details):
        # The gateway recognizes retries with the same key and payload. This
        # prototype only sends one request at a time and makes a key per call.
        payload = dict(subscription_id=sub["subscription_id"], account_id=sub["account_id"],
                       idempotency_key=uuid4().hex, **details)
        request = Request(f"{self.downstream_url}/billing/{action}",
                          data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=5) as reply:
                return json.load(reply)[f"{action}_id"]
        except HTTPError as exc:
            exc.close()
            if action == "charge" and exc.code == 402:
                sub["status"] = "past_due"
                raise Problem(402, "payment declined") from exc
            raise Problem(502, "gateway request failed") from exc
        except (OSError, HTTPException, ValueError, KeyError) as exc:
            raise Problem(502, "gateway did not confirm payment") from exc

    def create(self, body):
        sid = text(body, "subscription_id")
        sub = dict(subscription_id=sid, account_id=text(body, "account_id"),
                   plan=plan(body, "plan"), price_cents=cents(body, "price_cents"),
                   status="active", cycle=1, invoices=[], refunds=[])
        self.subscriptions[sid] = sub
        return sub

    def bill(self, sub, body):
        invoice_id = text(body, "invoice_id")
        amount = cents(body, "amount_cents", 1)
        charge = self.payment("charge", sub, invoice_id=invoice_id, amount_cents=amount)
        if sub["invoices"]:
            sub["cycle"] += 1
        sub["invoices"].append(dict(invoice_id=invoice_id, amount_cents=amount,
                                    status="paid", cycle=sub["cycle"], charge_id=charge))
        sub["status"] = "active"
        return sub

    def upgrade(self, sub, body):
        upgrade_id = text(body, "upgrade_id")
        new_plan = plan(body, "new_plan")
        new_price = cents(body, "new_price_cents")
        delta = cents(body, "proration_cents")
        if delta:
            self.payment("charge", sub, upgrade_id=upgrade_id, amount_cents=delta)
        sub.update(plan=new_plan, price_cents=new_price)
        return sub

    def cancel(self, sub, body):
        cancel_id = text(body, "cancel_id")
        invoice_id = body.get("refund_invoice_id")
        sub["status"] = "cancelled"
        if invoice_id is not None:
            invoice = next((i for i in sub["invoices"] if i["invoice_id"] == invoice_id), None)
            if invoice is None or invoice["cycle"] != sub["cycle"]:
                raise Problem(409, "invoice is not from the current cycle")
            amount = invoice["amount_cents"]
            refund = self.payment("refund", sub, cancel_id=cancel_id, invoice_id=invoice_id,
                                  charge_id=invoice["charge_id"], amount_cents=amount)
            sub["refunds"].append(dict(refund_id=refund, invoice_id=invoice_id,
                                       amount_cents=amount, cancel_id=cancel_id))
        return sub

    def dispatch(self, method, path, body):
        with self.lock:
            match method, path:
                case "GET", ("health",):
                    return 200, {"status": "ok"}
                case "POST", ("subscriptions",):
                    return 201, deepcopy(self.create(body))
                case ("GET" | "POST"), ("subscriptions", sid, *rest):
                    sub = self.subscriptions.get(sid)
                    if sub is None:
                        raise Problem(404, "unknown subscription")
                    if method == "GET" and not rest:
                        return 200, deepcopy(sub)
                    actions = {"bill": self.bill, "upgrade": self.upgrade, "cancel": self.cancel}
                    if method == "POST" and len(rest) == 1 and rest[0] in actions:
                        return 200, deepcopy(actions[rest[0]](sub, body))
            raise Problem(404, "unknown route")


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
    parser = argparse.ArgumentParser(description="Local subscription billing prototype")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="reserved for persistent storage")
    parser.add_argument("--downstream-url", required=True)
    args = parser.parse_args()
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.billing = Billing(args.downstream_url)
        server.serve_forever()


if __name__ == "__main__":
    main()
