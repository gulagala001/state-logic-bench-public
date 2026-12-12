"""Local HTTP adapter used by the editor windows."""
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from review import Workspace


class Handler(BaseHTTPRequestHandler):
    def send(self, code, result):
        payload = json.dumps(result).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/health":
            self.send(200, {"ready": True})
        elif self.path == "/snapshot":
            self.send(200, workspace.snapshot())
        else:
            self.send_error(404)

    def do_POST(self):
        actions = {"/preview": workspace.preview, "/apply": workspace.apply, "/undo": workspace.undo}
        if self.path not in actions:
            self.send_error(404)
            return
        try:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            response = actions[self.path](**request)
        except (KeyError, TypeError, ValueError) as error:
            self.send(409, {"error": str(error)})
        else:
            self.send(200, response)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--port", required=True, type=int)
    args = parser.parse_args()
    workspace = Workspace(args.workspace, args.state)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
