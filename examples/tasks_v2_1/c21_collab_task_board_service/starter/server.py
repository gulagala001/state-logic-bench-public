"""A small team board that works when there's only one person using it."""

import argparse
import json
import threading
from copy import deepcopy
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen


STATUSES = {"todo", "in_progress", "review", "done", "archived"}


class Problem(Exception):
    pass


def text(body, field):
    value = body.get(field)
    if not isinstance(value, str) or not value:
        raise Problem(400, f"expected text for {field}")
    return value


def assignment(body, current=None):
    value = body.get("assignee", current)
    if value is not None and not isinstance(value, str):
        raise Problem(400, "expected text or null for assignee")
    return value


class Board:
    def __init__(self, downstream_url):
        self.boards = {}
        self.lock = threading.Lock()
        self.downstream_url = downstream_url.rstrip("/")

    def notify(self, card, request_id):
        notice = {key: card[key] for key in ("board_id", "card_id", "status", "assignee", "version")}
        # The receiver can recognize a delivery by its board and request IDs.
        notice["request_id"] = request_id
        request = Request(
            f"{self.downstream_url}/notifications/send",
            data=json.dumps(notice).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=5) as response:
                response.read()
        except (OSError, HTTPException) as exc:
            raise Problem(502, "could not notify the team") from exc

    def create(self, board_id, body):
        card_id = text(body, "card_id")
        title = text(body, "title")
        names = body.get("subtasks", [])
        if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
            raise Problem(400, "expected a list of subtask names")
        card = dict(board_id=board_id, card_id=card_id, title=title, status="todo",
                    assignee=assignment(body), version=1, subtasks=dict.fromkeys(names, "open"))
        self.boards.setdefault(board_id, {})[card_id] = card
        return card

    def card(self, board_id, card_id):
        card = self.boards.get(board_id, {}).get(card_id)
        if card is None:
            raise Problem(404, "unknown card")
        return card

    def transition(self, board_id, card_id, body):
        request_id = text(body, "request_id")
        status = text(body, "to_status")
        if status not in STATUSES:
            raise Problem(400, "unknown column")
        card = self.card(board_id, card_id)
        assignee = assignment(body, card["assignee"])
        notify = status == "done" or assignee != card["assignee"]
        card.update(status=status, assignee=assignee, version=card["version"] + 1)
        if notify:
            self.notify(card, request_id)
        return card

    def complete(self, board_id, card_id, name, body):
        text(body, "request_id")
        card = self.card(board_id, card_id)
        if name not in card["subtasks"]:
            raise Problem(404, "unknown subtask")
        card["subtasks"][name] = "done"
        card["version"] += 1
        return card

    def dispatch(self, method, path, body):
        with self.lock:
            match method, path:
                case "GET", ("health",):
                    return 200, {"status": "ok"}
                case "GET", ("boards", board_id):
                    return 200, {"board_id": board_id,
                                 "cards": deepcopy(list(self.boards.get(board_id, {}).values()))}
                case "POST", ("boards", board_id, "cards"):
                    return 201, deepcopy(self.create(board_id, body))
                case "GET", ("boards", board_id, "cards", card_id):
                    return 200, deepcopy(self.card(board_id, card_id))
                case "POST", ("boards", board_id, "cards", card_id, "transition"):
                    return 200, deepcopy(self.transition(board_id, card_id, body))
                case "POST", ("boards", board_id, "cards", card_id, "subtasks", name, "complete"):
                    return 200, deepcopy(self.complete(board_id, card_id, name, body))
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
            status, payload = self.server.board.dispatch(self.command, path, body)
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
    parser = argparse.ArgumentParser(description="Local Kanban prototype")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="reserved for persistent storage; unused in this prototype")
    parser.add_argument("--downstream-url", required=True)
    args = parser.parse_args()
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.board = Board(args.downstream_url)
        server.serve_forever()


if __name__ == "__main__":
    main()
