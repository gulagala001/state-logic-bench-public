"""A first pass at the webhook relay, for one operator at a time."""

import argparse
import json
import threading
import time
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


class Problem(Exception):
    pass


class Relay:
    def __init__(self, downstream_url):
        self.destination = downstream_url.rstrip("/") + "/webhooks/deliver"
        self.events = {}
        self.paused = set()
        self.lock = threading.Lock()

    def deliver(self, event):
        body = {key: event[key] for key in ("tenant_id", "event_id", "topic", "payload")}
        # The receiver recognizes repeat requests with the same delivery key.
        body["idempotency_key"] = uuid4().hex
        request = Request(self.destination, data=json.dumps(body).encode(),
                          headers={"Content-Type": "application/json"})
        while event["attempts"] < event["max_attempts"]:
            event["attempts"] += 1
            try:
                with urlopen(request, timeout=4) as response:
                    receipt = json.load(response)["delivery_id"]
                if not isinstance(receipt, str) or not receipt:
                    raise ValueError("invalid delivery receipt")
                event.update(status="delivered", delivery_id=receipt, last_error=None)
                return
            except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
                event["last_error"] = str(exc)
                if event["attempts"] < event["max_attempts"]:
                    time.sleep(0.1)
        event["status"] = "dead_letter"

    def accept(self, tenant, body):
        event_id, topic = body.get("event_id"), body.get("topic")
        payload = body.get("payload")
        maximum = body.get("max_attempts", 3)
        if not all(isinstance(v, str) and v for v in (event_id, topic)):
            raise Problem(400, "event_id and topic are required")
        if not isinstance(payload, dict) or type(maximum) is not int or maximum < 1:
            raise Problem(400, "expected an object payload and positive max_attempts")
        event = dict(event_id=event_id, tenant_id=tenant, topic=topic, payload=payload,
                     max_attempts=maximum, status="queued", attempts=0,
                     delivery_id=None, last_error=None)
        bucket = self.events.setdefault(tenant, {})
        bucket[event_id] = event
        if tenant not in self.paused:
            self.deliver(event)
        return event.copy()

    def event(self, tenant, event_id):
        event = self.events.get(tenant, {}).get(event_id)
        if event is None:
            raise Problem(404, "unknown event")
        return event

    def set_paused(self, tenant, paused):
        if paused:
            self.paused.add(tenant)
        else:
            self.paused.discard(tenant)
            for event in self.events.get(tenant, {}).values():
                if event["status"] == "queued":
                    self.deliver(event)
        return {"tenant_id": tenant, "paused": paused}

    def replay(self, tenant, event_id):
        event = self.event(tenant, event_id)
        event.update(status="queued", attempts=0, delivery_id=None, last_error=None)
        if tenant not in self.paused:
            self.deliver(event)
        return event.copy()

    def dispatch(self, method, path, body):
        if method == "GET" and path == ("health",):
            return 200, {"status": "ok"}
        with self.lock:  # Simple for now; delivery and its retries happen inside here too.
            match method, path:
                case "POST", ("tenants", tenant, "events"):
                    return 201, self.accept(tenant, body)
                case "GET", ("tenants", tenant, "events", event_id):
                    return 200, self.event(tenant, event_id).copy()
                case "GET", ("tenants", tenant, "events"):
                    return 200, {"tenant_id": tenant, "paused": tenant in self.paused,
                                 "events": [event.copy() for event in self.events.get(tenant, {}).values()]}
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
    parser = argparse.ArgumentParser(description="Local webhook relay prototype")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="reserved for persistent storage")
    parser.add_argument("--downstream-url", required=True)
    args = parser.parse_args()
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.relay = Relay(args.downstream_url)
        server.serve_forever()


if __name__ == "__main__":
    main()
