"""Single-user prototype of the assistant's subagent runtime."""

import argparse
import json
import threading
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


class Problem(Exception):
    pass


def require_text(data, *fields):
    values = tuple(data.get(field) for field in fields)
    if any(not isinstance(value, str) or not value for value in values):
        raise Problem(400, "expected text for " + ", ".join(fields))
    return values


class Runtime:
    def __init__(self, downstream_url):
        self.downstream_url = downstream_url.rstrip("/")
        self.tasks = {}
        self.reports = {}
        self.lock = threading.Lock()

    def worker(self, action, task, **extra):
        # Keep task_id stable: the worker uses it to recognize replays.
        body = dict(task_id=task["task_id"], session_id=task["session_id"], **extra)
        request = Request(
            f"{self.downstream_url}/subagent/{action}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=5) as response:
            reply = json.load(response)
        if not isinstance(reply, dict):
            raise ValueError("invalid worker reply")
        return reply

    def report(self, task, status, **fields):
        for field in ("result", "question", "error"):
            task.pop(field, None)
        task.update(status=status, **fields)
        report_id = uuid4().hex
        self.reports.setdefault(task["session_id"], {})[report_id] = dict(
            report_id=report_id, task_id=task["task_id"], kind=status, acked=False,
            summary=next(iter(fields.values()), "Task cancelled"),
        )
        return task

    def run(self, action, task, **extra):
        try:
            reply = self.worker(action, task, **extra)
            status = reply.get("status")
            if action == "cancel" and status == "cancelled":
                return self.report(task, status)
            if action != "cancel" and status == "completed" and isinstance(reply.get("output"), str):
                return self.report(task, status, result=reply["output"])
            if action == "execute" and status == "need_input" and isinstance(reply.get("question"), str):
                return self.report(task, status, question=reply["question"])
            raise ValueError("unexpected worker reply")
        except (OSError, HTTPException, ValueError, RecursionError) as exc:
            return self.report(task, "failed", error=f"Worker {action} failed: {exc}")

    def submit(self, session_id, body):
        task_id, topic, instruction = require_text(body, "task_id", "topic", "instruction")
        task = dict(task_id=task_id, session_id=session_id, topic=topic,
                    instruction=instruction, status="running")
        self.tasks[session_id, task_id] = task
        return self.run("execute", task, topic=topic, instruction=instruction)

    def task(self, session_id, task_id):
        task = self.tasks.get((session_id, task_id))
        if task is None:
            raise Problem(404, "unknown task")
        return task

    def clarify(self, session_id, task_id, body):
        answer, = require_text(body, "answer")
        task = self.task(session_id, task_id)
        if task["status"] != "need_input":
            raise Problem(409, "task is not waiting for an answer")
        return self.run("clarify", task, answer=answer)

    def cancel(self, session_id, task_id):
        task = self.task(session_id, task_id)
        if task["status"] in {"completed", "failed", "cancelled"}:
            # This prototype mistakes a local label for a safe cancellation.
            return self.report(task, "cancelled")
        return self.run("cancel", task)

    def ack(self, session_id, report_id):
        report = self.reports.get(session_id, {}).get(report_id)
        if report is not None:
            report["acked"] = True
        return {"report_id": report_id, "status": "acknowledged"}

    def dispatch(self, method, path, body):
        with self.lock:  # Keep changes simple; this also blocks on the worker's HTTP response.
            match method, path:
                case "GET", ("health",):
                    return 200, {"status": "ok"}
                case "POST", ("sessions", session_id, "tasks"):
                    return 201, self.submit(session_id, body)
                case "POST", ("sessions", session_id, "tasks", task_id, "clarify"):
                    return 200, self.clarify(session_id, task_id, body)
                case "POST", ("sessions", session_id, "tasks", task_id, "cancel"):
                    return 200, self.cancel(session_id, task_id)
                case "GET", ("sessions", session_id):
                    return 200, {
                        "session_id": session_id,
                        "tasks": [task for (sid, _), task in self.tasks.items() if sid == session_id],
                        "unread_reports": [report for report in self.reports.get(session_id, {}).values()
                                           if not report["acked"]],
                    }
                case "POST", ("sessions", session_id, "reports", report_id, "ack"):
                    return 200, self.ack(session_id, report_id)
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
            body = self.body() if self.command == "POST" else None
            status, payload = self.server.runtime.dispatch(self.command, path, body)
        except Problem as exc:
            status, message = exc.args
            payload = {"error": message}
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
    parser = argparse.ArgumentParser(description="Local subagent runtime prototype")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="reserved for persistent storage; unused in this prototype")
    parser.add_argument("--downstream-url", required=True)
    args = parser.parse_args()
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.runtime = Runtime(args.downstream_url)
        server.serve_forever()


if __name__ == "__main__":
    main()
