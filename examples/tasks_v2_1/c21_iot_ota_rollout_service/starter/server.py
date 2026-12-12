"""Single-operator prototype for a staged fleet firmware rollout."""

import argparse
import json
import os
import threading
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener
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
    return {key: body[key] for key in fields}


class Rollouts:
    def __init__(self, downstream):
        self.endpoint = downstream.rstrip("/") + "/firmware/install"
        self.opener = build_opener(ProxyHandler({}))
        self.rows = {}
        self.lock = threading.Lock()

    def install(self, row, device_id):
        # The gateway deduplicates retries of the same install by idempotency_key.
        # A success returns install_id; 422 means definitive failure. A 503
        # means the gateway could not start this attempt. A lost reply is unknown.
        payload = {key: row[key] for key in ("rollout_id", "fleet_id", "firmware_version")}
        payload.update(device_id=device_id, idempotency_key=uuid4().hex)
        request = Request(self.endpoint, json.dumps(payload).encode(),
                          {"Content-Type": "application/json"})
        try:
            with self.opener.open(request, timeout=4) as response:
                receipt = json.load(response)["install_id"]
                if not text(receipt):
                    raise ValueError("missing install receipt")
        except HTTPError as exc:
            with exc:
                if exc.code == 422:
                    return dict(status="failed", install_id=None, error="install rejected")
        except (OSError, HTTPException, ValueError, KeyError, TypeError):
            pass
        else:
            return dict(status="succeeded", install_id=receipt, error=None)
        return dict(status="pending", install_id=None, error="gateway unavailable")

    def advance(self, row):
        row["status"] = "active"
        row["failure_count"] = 0
        for device_id in row["device_ids"]:
            device = row["devices"][device_id] = self.install(row, device_id)
            if device["status"] == "pending":
                return
            if device["status"] == "failed":
                row["failure_count"] += 1
        row["status"] = "completed"

    def read(self, rollout_id):
        if rollout_id not in self.rows:
            raise Problem(404, "unknown rollout")
        return self.rows[rollout_id]

    @staticmethod
    def snapshot(row):
        return dict(row, devices={key: device.copy() for key, device in row["devices"].items()})

    def dispatch(self, method, path, body):
        if method == "GET" and path == ("health",):
            return 200, {"status": "ok"}
        with self.lock:  # Slow gateway calls still run inside this lock.
            match method, path:
                case "POST", ("rollouts",):
                    spec = plan(body)
                    row = self.rows.get(spec["rollout_id"])
                    if row is not None and any(row[key] != value for key, value in spec.items()):
                        raise Problem(409, "rollout ID already has a different plan")
                    created = row is None
                    if created:
                        row = dict(spec, status="active", failure_count=0, devices={
                            key: dict(status="pending", install_id=None, error=None)
                            for key in spec["device_ids"]
                        })
                        self.rows[spec["rollout_id"]] = row
                    if row["status"] not in {"paused", "cancelled"}:
                        self.advance(row)
                    return (201 if created else 200), self.snapshot(row)
                case "GET", ("rollouts", rollout_id):
                    return 200, self.snapshot(self.read(rollout_id))
                case "POST", ("rollouts", rollout_id, "pause" | "resume" | "cancel" as action):
                    row = self.read(rollout_id)
                    if row["status"] not in {"completed", "cancelled"}:
                        if action == "pause":
                            row["status"] = "paused"
                        elif action == "resume":
                            self.advance(row)
                        else:
                            row["status"] = "cancelled"
                            for device in row["devices"].values():
                                if device["status"] == "pending":
                                    device.update(status="cancelled", error=None)
                    return 200, self.snapshot(row)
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
    parser = argparse.ArgumentParser(description="Local firmware rollout prototype")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="reserved for storage")
    downstream = os.environ.get("SLB_DOWNSTREAM_URL")
    parser.add_argument("--downstream-url", default=downstream, required=not downstream)
    args = parser.parse_args()
    with Server((args.host, args.port), Handler) as server:
        server.rollouts = Rollouts(args.downstream_url)
        server.serve_forever()


if __name__ == "__main__":
    main()
