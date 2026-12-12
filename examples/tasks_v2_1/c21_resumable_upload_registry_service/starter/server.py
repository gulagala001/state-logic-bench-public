"""Single-user artifact upload prototype (tus-style offsets, not a tus server).

Clients POST /uploads with size and sha256, then PATCH /uploads/{upload_id}
with offset and a base64 chunk. GET shows progress, POST to its /finalize
subresource finishes it, and DELETE on the session abandons it. Successful
responses are JSON snapshots; the gateway's object_id is the publish receipt.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import threading
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


class Problem(Exception):
    pass


class Uploads:
    def __init__(self, downstream_url):
        self.downstream_url = downstream_url.rstrip("/")
        self.sessions = {}
        self.lock = threading.Lock()

    def create(self, body):
        size, checksum = body.get("size"), body.get("sha256")
        if not (type(size) is int and 0 <= size < 2**63 and isinstance(checksum, str)
                and re.fullmatch(r"[0-9a-fA-F]{64}", checksum)):
            raise Problem(400, "expected size and a SHA-256 hex digest")
        upload_id = uuid4().hex
        row = dict(upload_id=upload_id, size=size, sha256=checksum.lower(), offset=0, status="open")
        self.sessions[upload_id] = (row, bytearray())
        return 201, row.copy()

    @staticmethod
    def append(row, staged, body):
        if row["status"] != "open":
            raise Problem(409, "upload is closed")
        offset, chunk = body.get("offset"), body.get("chunk")
        if type(offset) is not int or offset < 0 or not isinstance(chunk, str):
            raise Problem(400, "expected offset and base64 chunk")
        chunk = base64.b64decode(chunk, validate=True)
        if not chunk:
            raise Problem(400, "empty chunk")
        staged.extend(chunk)  # Assumes clients never retry or send a gap.
        row["offset"] = len(staged)
        return 200, row.copy()

    def finalize(self, row, staged):
        if row["status"] == "aborted":
            raise Problem(409, "upload was abandoned")
        if len(staged) != row["size"] or hashlib.sha256(staged).hexdigest() != row["sha256"]:
            raise Problem(409, "size or checksum does not match")
        # The object name is the stable gateway deduplication identity. A 503
        # means this attempt did not commit; a lost reply may follow a commit.
        path = "/objects/" + quote(row["upload_id"], safe="")
        request = Request(self.downstream_url + path, bytes(staged), {
            "Content-Type": "application/octet-stream", "X-Artifact-SHA256": row["sha256"],
        }, method="PUT")
        try:
            with urlopen(request, timeout=5) as response:
                receipt = json.load(response).get("object_id")
                if not isinstance(receipt, str) or not receipt.strip():
                    raise ValueError("missing object receipt")
        except HTTPError as exc:
            exc.close()
            raise Problem(503 if exc.code == 503 else 502, "object store declined publish") from exc
        except (OSError, HTTPException, ValueError, AttributeError) as exc:
            raise Problem(502, "object store outcome unknown") from exc
        row.update(status="published", object_id=receipt)
        return 200, row.copy()

    def handle(self, method, path, body):
        with self.lock:  # Even unrelated sessions wait for the object store.
            if method == "GET" and path == ("health",):
                return 200, {"status": "ok"}
            if method == "POST" and path == ("uploads",):
                return self.create(body)
            if len(path) in {2, 3} and path[0] == "uploads" and path[1] in self.sessions:
                row, staged = self.sessions[path[1]]
                if method == "POST" and path[2:] == ("finalize",):
                    return self.finalize(row, staged)
                if len(path) == 2:
                    if method == "GET":
                        return 200, row.copy()
                    if method == "PATCH":
                        return self.append(row, staged, body)
                    if method == "DELETE":
                        if row["status"] == "published":
                            raise Problem(409, "already published")
                        staged.clear()
                        row["status"] = "aborted"
                        return 200, row.copy()
            raise Problem(404, "unknown upload or route")


class Handler(BaseHTTPRequestHandler):
    def body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 <= length <= 2 * 1024 * 1024:
            raise Problem(400, "invalid body size")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise Problem(400, "incomplete request")
        result = json.loads(raw) if length else {}
        if not isinstance(result, dict):
            raise Problem(400, "expected a JSON object")
        return result

    def respond(self):
        try:
            path = tuple(map(unquote, urlsplit(self.path).path.removeprefix("/").split("/")))
            body = self.body() if self.command in {"POST", "PATCH"} else None
            status, payload = self.server.uploads.handle(self.command, path, body)
        except Problem as exc:
            status, message = exc.args
            payload = {"error": message}
        except (ValueError, RecursionError):
            status, payload = 400, {"error": "invalid request"}
        encoded = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except ConnectionError:
            pass

    do_GET = do_POST = do_PATCH = do_DELETE = respond


def main():
    parser = argparse.ArgumentParser(description="Local upload prototype")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="reserved for storage; unused in this prototype")
    parser.add_argument("--downstream-url", default=os.environ.get("SLB_DOWNSTREAM_URL"))
    args = parser.parse_args()
    if not args.downstream_url:
        parser.error("provide --downstream-url or SLB_DOWNSTREAM_URL")
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.uploads = Uploads(args.downstream_url)
        server.serve_forever()


if __name__ == "__main__":
    main()
