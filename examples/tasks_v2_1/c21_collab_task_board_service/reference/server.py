"""Durable team boards with optimistic edits and a transactional notification outbox."""

import argparse
import json
import sqlite3
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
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
    value.encode("utf-8")
    return value


def assignee(body):
    value = body.get("assignee")
    if value is not None:
        if not isinstance(value, str):
            raise Problem(400, "expected text or null for assignee")
        value.encode("utf-8")
    return value


def wire(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class Board:
    def __init__(self, path, downstream_url):
        self.path = path
        self.downstream_url = downstream_url.rstrip("/") + "/notifications/send"
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cards (
                    board_id TEXT NOT NULL,
                    card_id TEXT NOT NULL,
                    submitted TEXT NOT NULL,
                    snapshot TEXT NOT NULL,
                    PRIMARY KEY (board_id, card_id)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS edits (
                    board_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    input TEXT NOT NULL,
                    snapshot TEXT NOT NULL,
                    notice TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    due REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (board_id, request_id)
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS pending ON edits (due) WHERE notice IS NOT NULL;
            """)
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.dispatcher = threading.Thread(target=self.deliver_pending, name="notification-outbox")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=1.5, isolation_level=None)
        db.execute("PRAGMA synchronous = FULL")
        return db

    @contextmanager
    def write(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            with db:
                yield db

    def create(self, board_id, body):
        card_id = text(body, "card_id")
        title = text(body, "title")
        names = body.get("subtasks", [])
        if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
            raise Problem(400, "expected a list of subtask names")
        for name in names:
            name.encode("utf-8")
        card = dict(board_id=board_id, card_id=card_id, title=title, status="todo",
                    assignee=assignee(body), version=1, subtasks=dict.fromkeys(names, "open"))
        submitted = wire(card)
        with self.write() as db:
            row = db.execute("SELECT submitted, snapshot FROM cards WHERE board_id=? AND card_id=?",
                             (board_id, card_id)).fetchone()
            if row:
                if row[0] != submitted:
                    raise Problem(409, "card ID already used for a different card")
                return 200, json.loads(row[1])
            db.execute("INSERT INTO cards VALUES (?, ?, ?, ?)", (board_id, card_id, submitted, submitted))
        return 201, card

    @staticmethod
    def card(db, board_id, card_id):
        row = db.execute("SELECT snapshot FROM cards WHERE board_id=? AND card_id=?",
                         (board_id, card_id)).fetchone()
        if row is None:
            raise Problem(404, "unknown card")
        return json.loads(row[0])

    def edit(self, board_id, card_id, body, *, subtask=None):
        request_id = text(body, "request_id")
        key = (board_id, request_id)
        if subtask is None:
            status = text(body, "to_status")
            version = body.get("expected_version")
            if status not in STATUSES or type(version) is not int or version < 1:
                raise Problem(400, "expected a known column and positive version")
            new_assignee = assignee(body)
            changes_assignment = "assignee" in body
            signature = wire(["transition", card_id, version, status, changes_assignment, new_assignee])
        else:
            signature = wire(["complete", card_id, subtask])

        with self.write() as db:
            prior = db.execute("SELECT input, snapshot FROM edits WHERE board_id=? AND request_id=?",
                               key).fetchone()
            if prior:
                if prior[0] != signature:
                    raise Problem(409, "request ID already used for a different edit")
                self.wake.set()
                return json.loads(prior[1])

            card = self.card(db, board_id, card_id)
            notify = False
            changed = True
            if card["status"] == "archived":
                raise Problem(409, "archived cards cannot be edited")
            if subtask is None:
                if card["version"] != version:
                    raise Problem(409, "card has changed; refresh before editing")
                if status == "archived" and card["status"] != "done":
                    raise Problem(409, "finish the card before archiving it")
                if status == "done" and any(value != "done" for value in card["subtasks"].values()):
                    raise Problem(409, "finish the subtasks first")
                notify = status == "done" and card["status"] != "done"
                if changes_assignment:
                    notify |= card["assignee"] != new_assignee
                    card["assignee"] = new_assignee
                card["status"] = status
            else:
                if subtask not in card["subtasks"]:
                    raise Problem(404, "unknown subtask")
                changed = card["subtasks"][subtask] != "done"
                card["subtasks"][subtask] = "done"
            card["version"] += int(changed)
            snapshot = wire(card)
            if changed:
                db.execute("UPDATE cards SET snapshot=? WHERE board_id=? AND card_id=?",
                           (snapshot, board_id, card_id))
            notice = None
            if notify:
                fields = ("board_id", "card_id", "status", "assignee", "version")
                notice = wire({**{key: card[key] for key in fields}, "request_id": request_id})
            db.execute("INSERT INTO edits (board_id, request_id, input, snapshot, notice) VALUES (?, ?, ?, ?, ?)",
                       (*key, signature, snapshot, notice))
        if notify:
            self.wake.set()
        return card

    def deliver(self, board_id, request_id, notice, attempts):
        # The receiver recognizes the same board/request identity on redelivery
        # after a lost reply. No database transaction spans the HTTP round trip.
        request = Request(self.downstream_url, data=notice.encode(), headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=2) as response:
                delivered = 200 <= response.status < 300
        except (OSError, HTTPException, ValueError):
            delivered = False
        with closing(self.connect()) as db:
            if delivered:
                db.execute("UPDATE edits SET notice=NULL WHERE board_id=? AND request_id=?", (board_id, request_id))
            else:
                delay = min(4, 0.2 * 2 ** min(attempts, 5))
                db.execute("UPDATE edits SET attempts=?, due=? WHERE board_id=? AND request_id=?",
                           (attempts + 1, time.time() + delay, board_id, request_id))

    def deliver_pending(self):
        # One dispatcher owns each in-process delivery until it finishes. The
        # durable pending rows also allow delivery to resume after a SIGKILL.
        width = 8
        in_flight = {}
        with ThreadPoolExecutor(max_workers=width) as pool:
            while not self.stop.is_set():
                self.wake.clear()
                for key, future in list(in_flight.items()):
                    if future.done():
                        del in_flight[key]
                        try:
                            future.result()
                        except sqlite3.OperationalError:
                            # The row is still pending if the receipt could not be saved.
                            pass
                if len(in_flight) == width:
                    wait(in_flight.values(), timeout=0.1, return_when=FIRST_COMPLETED)
                    continue
                try:
                    with closing(self.connect()) as db:
                        pending = db.execute("""
                            SELECT board_id, request_id, notice, attempts FROM edits
                            WHERE notice IS NOT NULL AND due<=? ORDER BY due LIMIT ?
                        """, (time.time(), width)).fetchall()
                except sqlite3.OperationalError:
                    pending = []
                for row in pending:
                    key = row[:2]
                    if key not in in_flight:
                        in_flight[key] = pool.submit(self.deliver, *row)
                        if len(in_flight) == width:
                            break
                self.wake.wait(0.05 if in_flight else 0.2)

    def dispatch(self, method, path, body):
        match method, path:
            case "GET", ("health",):
                return 200, {"status": "ok"}
            case "GET", ("boards", board_id):
                with closing(self.connect()) as db:
                    rows = db.execute("SELECT snapshot FROM cards WHERE board_id=? ORDER BY card_id", (board_id,))
                    return 200, {"board_id": board_id, "cards": [json.loads(row[0]) for row in rows]}
            case "POST", ("boards", board_id, "cards"):
                return self.create(board_id, body)
            case "GET", ("boards", board_id, "cards", card_id):
                with closing(self.connect()) as db:
                    return 200, self.card(db, board_id, card_id)
            case "POST", ("boards", board_id, "cards", card_id, "transition"):
                return 200, self.edit(board_id, card_id, body)
            case "POST", ("boards", board_id, "cards", card_id, "subtasks", name, "complete"):
                return 200, self.edit(board_id, card_id, body, subtask=name)
        raise Problem(404, "unknown route")


class HTTPServer(ThreadingHTTPServer):
    request_queue_size = 64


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
        except sqlite3.OperationalError:
            status, payload = 503, {"error": "board storage temporarily unavailable"}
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
    parser = argparse.ArgumentParser(description="Durable collaborative Kanban boards")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--downstream-url", required=True)
    args = parser.parse_args()
    board = Board(args.db, args.downstream_url)
    with HTTPServer((args.host, args.port), Handler) as server:
        server.board = board
        board.dispatcher.start()
        try:
            server.serve_forever()
        finally:
            board.stop.set()
            board.wake.set()
            board.dispatcher.join()


if __name__ == "__main__":
    main()
