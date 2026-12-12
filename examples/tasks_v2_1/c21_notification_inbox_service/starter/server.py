"""First pass at a notification inbox for one person trying it out."""

import argparse
import json
import os
import threading
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


FIELDS = ("notification_id", "channel", "priority", "message")


class Problem(Exception):
    pass


class Inbox:
    def __init__(self, downstream_url):
        self.destination = downstream_url.rstrip("/") + "/push/send"
        self.notifications = {}
        self.mutes = {}
        self.watermarks = {}
        self.lock = threading.Lock()

    def push(self, user, item):
        body = {field: item[field] for field in FIELDS}
        # The gateway accepts a delivery key. Give each attempt one.
        body.update(user_id=user, idempotency_key=uuid4().hex)
        request = Request(self.destination, json.dumps(body).encode(), {"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=1.8) as reply:
                item["push_status"] = "sent" if json.load(reply).get("push_id") else "pending"
        except (OSError, HTTPException, ValueError):
            item["push_status"] = "pending"

    def view(self, user, item):
        return {**item, "read": item["read"] or item["seq"] <= self.watermarks.get(user, 0)}

    def dispatch(self, method, path, body):
        parts = [unquote(part) for part in path.strip("/").split("/")]
        if method == "GET" and parts == ["health"]:
            return 200, {"status": "ok"}
        if len(parts) < 3 or parts[0] != "users" or not parts[1]:
            raise Problem(404, "unknown route")
        user, resource = parts[1:3]
        tail = parts[3:]
        with self.lock:
            items = self.notifications.setdefault(user, {})
            muted = self.mutes.setdefault(user, set())
            if resource == "mutes":
                if method == "POST" and len(tail) == 1 and tail[0]:
                    value = body.get("muted")
                    if type(value) is not bool:
                        raise Problem(400, "muted must be true or false")
                    (muted.add if value else muted.discard)(tail[0])
                elif method != "GET" or tail:
                    raise Problem(404, "unknown route")
                return 200, {"user_id": user, "muted_channels": sorted(muted)}
            if resource != "inbox":
                raise Problem(404, "unknown route")
            if method == "GET" and not tail:
                return 200, {"user_id": user, "cursor": len(items),
                             "read_through": self.watermarks.get(user, 0),
                             "notifications": [self.view(user, item) for item in reversed(items.values())]}
            if method == "POST" and not tail:
                values = {field: body.get(field) for field in FIELDS}
                if any(not isinstance(value, str) or not value for value in values.values()):
                    raise Problem(400, "expected notification ID, channel, priority and message")
                if values["priority"] not in {"normal", "high"}:
                    raise Problem(400, "unknown priority")
                key = values["notification_id"]
                item = items.get(key)
                if item is None:
                    item = items[key] = {**values, "seq": len(items) + 1, "read": False,
                                         "push_status": "suppressed"}
                elif any(item[field] != values[field] for field in FIELDS):
                    raise Problem(409, "notification ID already in use")
                if item["priority"] == "high" and item["channel"] not in muted:
                    self.push(user, item)
                return 200, self.view(user, item)
            if method == "POST" and tail == ["read-all"]:
                # A device tells us the last cursor it saw in the inbox.
                through = body.get("through")
                if type(through) is not int or through < 0:
                    raise Problem(400, "through must be a nonnegative cursor")
                self.watermarks[user] = through
                return 200, {"read_through": through}
            if method == "POST" and len(tail) == 2 and tail[1] == "read":
                item = items.get(tail[0])
                if item is None:
                    raise Problem(404, "unknown notification")
                item["read"] = True
                return 200, self.view(user, item)
            raise Problem(404, "unknown route")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def respond(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= 32_768:
                raise ValueError("invalid body length")
            body = json.loads(self.rfile.read(length)) if length else {}
            if not isinstance(body, dict):
                raise ValueError("expected an object")
            status, payload = self.server.inbox.dispatch(self.command, urlsplit(self.path).path, body)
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
        except OSError:
            pass

    do_GET = do_POST = respond


def main():
    parser = argparse.ArgumentParser(description="Notification inbox prototype")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="reserved for persistent storage")
    parser.add_argument("--downstream-url", default=os.environ.get("SLB_DOWNSTREAM_URL"))
    args = parser.parse_args()
    if not args.downstream_url:
        parser.error("set --downstream-url or SLB_DOWNSTREAM_URL")
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.inbox = Inbox(args.downstream_url)
        server.serve_forever()


if __name__ == "__main__":
    main()
