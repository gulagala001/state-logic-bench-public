"""Shared wire and lifecycle helpers for the loopback service fixtures."""

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


class _GatewayServer(ThreadingHTTPServer):
    daemon_threads = False
    request_queue_size = 64

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(2)
        return sock, address


class _WireReplyHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, wire):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(wire)))
        self.end_headers()
        self.wfile.write(wire)


class _JsonReplyHandler(_WireReplyHandler):
    def reply(self, status, body):
        super().reply(status, json.dumps(body).encode("utf-8"))


def _server_thread(server, *, daemon=None):
    return threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=daemon)


class _Listener:
    def _start_listener(self, handler, *, daemon=None):
        self.server = _GatewayServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = _server_thread(self.server, daemon=daemon)
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


@contextmanager
def _restart_with_listener(ctx, listener_type):
    # The runner reads ctx.proxy.url on restart; keep the original ledger alive.
    ledger = ctx.proxy
    with listener_type(ledger) as listener:
        ctx.proxy = listener
        try:
            ctx.restart()
            yield listener
        finally:
            ctx.proxy = ledger
