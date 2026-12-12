"""Local prototype for submitting and running batch jobs."""

import argparse
import json
import math
import threading
import time
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


class Problem(Exception):
    pass


def field(body, name, kind):
    value = body.get(name)
    if not isinstance(value, kind) or (kind is str and not value):
        raise Problem(400, f"invalid {name}")
    return value


def duration(body):
    value = body.get("lease_seconds")
    if type(value) not in (int, float) or value <= 0 or not math.isfinite(value):
        raise Problem(400, "invalid lease_seconds")
    return value


class Queue:
    def __init__(self, downstream_url):
        self.url = downstream_url.rstrip("/")
        self.jobs = {}
        self.lock = threading.Lock()

    @staticmethod
    def snapshot(job):
        return {key: job[key] for key in (
            "job_id", "queue", "status", "attempts", "lease_token", "result", "error", "payload",
        )}

    def enqueue(self, queue, body):
        job_id = field(body, "job_id", str)
        payload = field(body, "payload", dict)
        maximum = body.get("max_attempts", 3)
        if type(maximum) is not int or maximum < 1:
            raise Problem(400, "invalid max_attempts")
        job = dict(job_id=job_id, queue=queue, payload=payload, max_attempts=maximum,
                   status="queued", attempts=0, lease_token=None, result=None, error=None)
        self.jobs[job_id] = job
        return self.snapshot(job)

    def claim(self, queue, body):
        worker = field(body, "worker_id", str)
        seconds = duration(body)
        for job in self.jobs.values():
            if job["queue"] == queue and job["status"] == "queued":
                job.update(status="leased", attempts=job["attempts"] + 1, error=None,
                           worker=worker, lease_token=uuid4().hex, expires=time.time() + seconds)
                return self.snapshot(job)
        return {"job": None}

    def lookup(self, job_id):
        if job_id not in self.jobs:
            raise Problem(404, "unknown job")
        return self.jobs[job_id]

    def notify(self, job):
        # The receiver uses job_id to recognize the same outcome on a retry.
        payload = {key: job[key] for key in ("job_id", "queue", "status", "result", "error")}
        request = Request(f"{self.url}/callbacks/job_done", data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=5):
                pass
        except (OSError, HTTPException):
            pass  # Best effort for now.

    def update(self, job, action, body):
        if action == "cancel":
            if job["status"] in {"queued", "leased"}:
                job.update(status="cancelled", lease_token=None)
            return self.snapshot(job)
        field(body, "lease_token", str)
        if job["status"] != "leased":
            raise Problem(409, "job is not leased")
        if action == "heartbeat":
            job["expires"] = time.time() + duration(body)
        elif action == "complete":
            result = field(body, "result", dict)
            job.update(status="completed", result=result, error=None, lease_token=None)
            self.notify(job)
        elif action == "fail":
            error = field(body, "error", str)
            status = "queued" if job["attempts"] < job["max_attempts"] else "dead_letter"
            job.update(status=status, error=error, lease_token=None)
            if status == "dead_letter":
                self.notify(job)
        return self.snapshot(job)

    def dispatch(self, method, path, body):
        with self.lock:
            match method, path:
                case "GET", ("health",):
                    return 200, {"status": "ok"}
                case "POST", ("queues", queue, "jobs"):
                    return 201, self.enqueue(queue, body)
                case "POST", ("queues", queue, "claim"):
                    return 200, self.claim(queue, body)
                case "GET", ("jobs", job_id):
                    return 200, self.snapshot(self.lookup(job_id))
                case "POST", ("jobs", job_id, action) if action in {
                    "heartbeat", "complete", "fail", "cancel",
                }:
                    return 200, self.update(self.lookup(job_id), action, body)
            raise Problem(404, "unknown route")


class Handler(BaseHTTPRequestHandler):
    def respond(self):
        try:
            path = tuple(map(unquote, urlsplit(self.path).path.removeprefix("/").split("/")))
            if not all(path):
                raise Problem(404, "unknown route")
            body = {}
            if self.command == "POST":
                size = int(self.headers.get("Content-Length", 0))
                if not 0 <= size <= 1024 * 1024:
                    raise Problem(400, "invalid request body size")
                if size:
                    body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise Problem(400, "expected a JSON object")
            status, payload = self.server.queue.dispatch(self.command, path, body)
        except Problem as exc:
            status, message = exc.args
            payload = {"error": message}
        except (ValueError, OverflowError, RecursionError):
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
    parser = argparse.ArgumentParser(description="Local batch job queue prototype")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="reserved for future persistent storage")
    parser.add_argument("--downstream-url", required=True)
    args = parser.parse_args()
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.queue = Queue(args.downstream_url)
        server.serve_forever()


if __name__ == "__main__":
    main()
