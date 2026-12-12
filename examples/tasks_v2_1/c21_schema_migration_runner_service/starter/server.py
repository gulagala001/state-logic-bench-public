"""Single-user migration prototype: run this file to serve the HTTP API."""

import argparse
import json
import os
import threading
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen


class Problem(Exception):
    pass


def text(value):
    return isinstance(value, str) and bool(value.strip())


class Runner:
    def __init__(self, downstream_url):
        self.downstream_url = downstream_url.rstrip("/")
        self.history = {}
        self.lock = threading.Lock()

    def apply(self, database, data):
        version, checksum, script = (data.get(field) for field in ("version", "checksum", "script"))
        if not (type(version) is int and version > 0 and text(checksum) and text(script)):
            raise Problem(400, "expected a positive integer version, checksum, and script")
        history = self.history.setdefault(database, {})
        if version in history:
            return 200, history[version].copy()
        if history and version < max(history):
            raise Problem(409, "version predates the migration history")

        # POST /ddl/apply takes database, version, checksum and script. Retries
        # of that same submission can get the original {"receipt": ...} back.
        # A 422 is a definitive rejection; a 500 is a temporary gateway failure.
        payload = dict(database=database, version=version, checksum=checksum, script=script)
        request = Request(self.downstream_url + "/ddl/apply", json.dumps(payload).encode(),
                          {"Content-Type": "application/json"})
        row = history[version] = dict(version=version, checksum=checksum, status="applied")
        try:
            with urlopen(request, timeout=5) as response:
                row["receipt"] = json.load(response)["receipt"]
        except HTTPError as exc:
            code = exc.code
            exc.close()
            raise Problem(422 if code == 422 else 503, "gateway declined the migration") from exc
        except (OSError, HTTPException, ValueError, KeyError) as exc:
            raise Problem(502, "missing gateway receipt") from exc
        return 201, row.copy()

    def handle(self, method, path, data):
        with self.lock:
            match method, path:
                case "GET", ("health",):
                    return 200, {"status": "ok"}
                case "GET", ("databases", database, "migrations"):
                    history = self.history.get(database, {})
                    return 200, dict(database=database, migrations=[history[v].copy() for v in sorted(history)])
                case "POST", ("databases", database, "migrations"):
                    return self.apply(database, data)
        raise Problem(404, "unknown route")


class Handler(BaseHTTPRequestHandler):
    def body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 60 * 1024:
            raise Problem(400, "invalid request body size")
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise Problem(400, "expected a JSON object")
        return data

    def respond(self):
        try:
            segments = urlsplit(self.path).path.removeprefix("/").split("/")
            if not all(segments):
                raise Problem(404, "unknown route")
            path = tuple(unquote(segment, errors="strict") for segment in segments)
            if len(path) > 1 and not text(path[1]):
                raise Problem(400, "empty database name")
            data = self.body() if self.command == "POST" else None
            status, payload = self.server.runner.handle(self.command, path, data)
        except Problem as exc:
            status, error = exc.args
            payload = {"error": error}
        except (ValueError, RecursionError):
            status, payload = 400, {"error": "invalid request"}
        except OSError:
            return
        encoded = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except OSError:
            pass

    do_GET = do_POST = respond


def main():
    parser = argparse.ArgumentParser(description="Local schema migration prototype")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="reserved for storage; unused in this prototype")
    parser.add_argument("--downstream-url", default=os.environ.get("SLB_DOWNSTREAM_URL"))
    args = parser.parse_args()
    if not args.downstream_url:
        parser.error("set --downstream-url or SLB_DOWNSTREAM_URL")
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.runner = Runner(args.downstream_url)
        server.serve_forever()


if __name__ == "__main__":
    main()
