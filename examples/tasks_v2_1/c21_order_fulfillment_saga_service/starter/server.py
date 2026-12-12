"""Single-user order fulfillment prototype."""

import argparse
import json
import threading
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen


ACTIONS = {
    "reserve": ("/inventory/reserve", "sku", "qty"),
    "charge": ("/payments/charge", "amount_cents"),
    "dispatch": ("/shipping/dispatch", "sku", "qty"),
    "refund": ("/payments/refund", "amount_cents"),
    "release": ("/inventory/release", "sku", "qty"),
}


class Problem(Exception):
    pass


class GatewayFailure(Exception):
    pass


def text(value):
    return isinstance(value, str) and bool(value.strip())


class Fulfillment:
    def __init__(self, downstream_url):
        self.downstream_url = downstream_url.rstrip("/")
        self.orders = {}
        self.lock = threading.Lock()

    def gateway(self, action, order):
        route, *fields = ACTIONS[action]
        # The gateway recognizes retries by order_id within each operation.
        payload = {field: order[field] for field in ("order_id", *fields)}
        request = Request(self.downstream_url + route, json.dumps(payload).encode(),
                          {"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=5) as response:
                receipt = json.load(response)
                if not isinstance(receipt, dict) or not text(receipt.get(f"{action}_id")):
                    raise ValueError("missing gateway receipt")
        except HTTPError as exc:
            with exc:
                try:
                    message = json.load(exc)["error"]
                except (OSError, HTTPException, ValueError, TypeError, KeyError, RecursionError):
                    message = f"gateway HTTP {exc.code}"
            code = {422: 422, 500: 503}.get(exc.code, 502)
            raise GatewayFailure(code, f"{action}: {message}") from exc
        except (OSError, HTTPException, ValueError, RecursionError) as exc:
            raise GatewayFailure(502, f"{action}: gateway outcome unknown") from exc
        order["steps"][action] = True

    def order(self, order_id):
        order = self.orders.get(order_id)
        if order is None:
            raise Problem(404, "unknown order")
        return order

    @staticmethod
    def snapshot(order):
        return dict(order, steps=order["steps"].copy())

    def submit(self, data):
        order_id, sku = data.get("order_id"), data.get("sku")
        qty, amount = data.get("qty"), data.get("amount_cents")
        if not (text(order_id) and text(sku) and type(qty) is int and qty > 0
                and type(amount) is int and amount > 0):
            raise Problem(400, "expected order_id, sku, positive qty and positive amount_cents")
        order = dict(order_id=order_id, sku=sku, qty=qty, amount_cents=amount,
                     status="pending", steps=dict.fromkeys(ACTIONS, False))
        self.orders[order_id] = order
        try:
            for action in ("reserve", "charge", "dispatch"):
                self.gateway(action, order)
        except GatewayFailure as exc:
            code, order["error"] = exc.args
            if code == 422:
                order["status"] = "failed"
            return code, self.snapshot(order)
        order["status"] = "fulfilled"
        return 201, self.snapshot(order)

    def cancel(self, order_id):
        order = self.order(order_id)
        if order["steps"]["dispatch"]:
            raise Problem(409, "order has already shipped")
        order["status"] = "cancelling"
        try:
            if order["steps"]["charge"]:
                self.gateway("refund", order)
            if order["steps"]["reserve"]:
                self.gateway("release", order)
        except GatewayFailure as exc:
            code, order["error"] = exc.args
            return code, self.snapshot(order)
        order["status"] = "cancelled"
        order.pop("error", None)
        return 200, self.snapshot(order)

    def handle(self, method, path, data):
        with self.lock:  # Also held while the gateway is answering.
            match method, path:
                case "GET", ("health",):
                    return 200, {"status": "ok"}
                case "GET", ("orders", order_id):
                    return 200, self.snapshot(self.order(order_id))
                case "POST", ("orders",):
                    return self.submit(data)
                case "POST", ("orders", order_id, "cancel"):
                    return self.cancel(order_id)
            raise Problem(404, "unknown route")


class Handler(BaseHTTPRequestHandler):
    def body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 <= size <= 1024 * 1024:
            raise Problem(400, "invalid request body size")
        data = json.loads(self.rfile.read(size)) if size else {}
        if not isinstance(data, dict):
            raise Problem(400, "expected a JSON object")
        return data

    def respond(self):
        try:
            segments = urlsplit(self.path).path.removeprefix("/").split("/")
            if not all(segments):
                raise Problem(404, "unknown route")
            path = tuple(map(unquote, segments))
            data = self.body() if self.command == "POST" else None
            status, payload = self.server.fulfillment.handle(self.command, path, data)
        except Problem as exc:
            status, error = exc.args
            payload = {"error": error}
        except (ValueError, RecursionError):
            status, payload = 400, {"error": "invalid request"}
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
    parser = argparse.ArgumentParser(description="Local order fulfillment prototype")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="reserved for storage; unused in this prototype")
    parser.add_argument("--downstream-url", required=True)
    args = parser.parse_args()
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.fulfillment = Fulfillment(args.downstream_url)
        server.serve_forever()


if __name__ == "__main__":
    main()
