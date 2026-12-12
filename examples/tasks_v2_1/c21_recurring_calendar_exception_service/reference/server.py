"""Independent reference; bounded named-time-zone weekly calendar service."""

import argparse
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


WEEK = timedelta(weeks=1)


class Problem(ValueError):
    def __init__(self, status, text):
        super().__init__(text)
        self.status = status


def local_minute(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", value):
        raise Problem(400, "expected a local date and minute")
    return datetime.fromisoformat(value)


def instant(value):
    if not isinstance(value, str) or len(value) > 45:
        raise Problem(400, "invalid time")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise Problem(400, "expected an offset date-time")
    return parsed.astimezone(UTC)


def local_instant(local, zone):
    # Keep local wall time, prefer the first fold, and omit nonexistent starts.
    chosen = local.replace(tzinfo=zone, fold=0).astimezone(UTC)
    if chosen.astimezone(zone).replace(tzinfo=None) != local:
        return None
    return chosen


class Calendar:
    def __init__(self, path):
        self.path = path
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS series (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, tzid TEXT NOT NULL,
                local_start TEXT NOT NULL, count INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS exceptions (
                series_id TEXT NOT NULL REFERENCES series(id), original TEXT NOT NULL,
                new_utc TEXT, PRIMARY KEY (series_id, original)
            )""")

    @contextmanager
    def transaction(self, write=True):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def create(self, body):
        if not isinstance(body, dict):
            raise Problem(400, "expected a series object")
        key, title, tzid = (body.get(name) for name in ("id", "title", "tzid"))
        count, start = body.get("count"), body.get("local_start")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", key):
            raise Problem(400, "invalid series id")
        if not isinstance(title, str) or not title.strip() or len(title) > 512:
            raise Problem(400, "invalid title")
        if not isinstance(tzid, str) or len(tzid) > 100:
            raise Problem(400, "invalid time zone")
        try:
            zone = ZoneInfo(tzid)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise Problem(400, "unknown time zone") from exc
        if type(count) is not int or not 1 <= count <= 520:
            raise Problem(400, "invalid occurrence count")
        first = local_minute(start)
        if local_instant(first, zone) is None:
            raise Problem(400, "series starts at a nonexistent local time")
        # Expand once to reject an overflowing series, including skipped local starts.
        for _ in self.occurrence_starts(first, zone, count):
            pass
        row = (title, tzid, start, count)
        with self.transaction() as db:
            existing = db.execute(
                "SELECT title, tzid, local_start, count FROM series WHERE id=?", (key,),
            ).fetchone()
            if existing is not None and existing != row:
                raise Problem(409, "series id belongs to a different event")
            if existing is None:
                db.execute("INSERT INTO series VALUES (?, ?, ?, ?, ?)", (key, *row))
        return 201 if existing is None else 200, {"id": key}

    @staticmethod
    def occurrence_starts(first, zone, count):
        # In the RFC recurrence rule, skipped nonexistent local starts do not count.
        index = emitted = 0
        while emitted < count:
            local = first + index * WEEK
            scheduled = local_instant(local, zone)
            index += 1
            if scheduled is not None:
                emitted += 1
                yield local.isoformat(timespec="minutes"), scheduled

    def edit(self, key, token, body):
        if not isinstance(body, dict):
            raise Problem(400, "expected an edit object")
        local_minute(token)
        if set(body) == {"cancelled"} and body["cancelled"] is True:
            target = None
        elif set(body) == {"start"}:
            target = instant(body["start"])
        else:
            raise Problem(400, "edit one start or cancel one occurrence")
        with self.transaction() as db:
            row = db.execute(
                "SELECT tzid, local_start, count FROM series WHERE id=?", (key,),
            ).fetchone()
            if row is None:
                raise Problem(404, "series not found")
            zone, first = ZoneInfo(row[0]), local_minute(row[1])
            if not any(original == token for original, _ in self.occurrence_starts(first, zone, row[2])):
                raise Problem(404, "occurrence not found")
            if target is not None:
                # Guarantee that a persisted move is representable in the office zone.
                target.astimezone(zone)
            exception_key = token
            db.execute(
                """INSERT INTO exceptions VALUES (?, ?, ?) ON CONFLICT(series_id, original)
                   DO UPDATE SET new_utc=excluded.new_utc""",
                (key, exception_key, target.isoformat() if target is not None else None),
            )
        return 200, {"occurrence_id": token}

    def list(self, lo, hi):
        if hi <= lo:
            raise Problem(400, "window end must follow start")
        with self.transaction(write=False) as db:
            rows = db.execute("SELECT id, title, tzid, local_start, count FROM series").fetchall()
            all_changes = db.execute("SELECT series_id, original, new_utc FROM exceptions").fetchall()
        changes = {(key, token): instant(value) if value is not None else None
                   for key, token, value in all_changes}
        out = []
        for key, title, tzid, raw_first, count in rows:
            zone = ZoneInfo(tzid)
            first = local_minute(raw_first)
            for token, scheduled in self.occurrence_starts(first, zone, count):
                effective = changes.get((key, token), scheduled)
                if effective is not None and lo <= effective < hi:
                    out.append((effective, key, token, {
                        "series_id": key, "occurrence_id": token, "title": title,
                        "start": effective.astimezone(zone).isoformat(),
                    }))
        return 200, {"occurrences": [row[3] for row in sorted(out)]}


def make_handler(calendar):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def read_json(self):
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16384:
                raise Problem(400, "invalid body size")
            return json.loads(self.rfile.read(size))

        def reply(self, status, body):
            wire = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            try:
                self.wfile.write(wire)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def dispatch(self):
            url = urlsplit(self.path)
            if self.command == "GET":
                if url.path == "/health":
                    return 200, {"status": "ok"}
                if url.path == "/occurrences":
                    query = parse_qs(url.query)
                    if set(query) != {"from", "until"} or any(len(values) != 1 for values in query.values()):
                        raise Problem(400, "provide both window boundaries")
                    return calendar.list(instant(query["from"][0]), instant(query["until"][0]))
            if self.command == "POST" and url.path == "/series":
                return calendar.create(self.read_json())
            if self.command == "PUT":
                parts = [unquote(part) for part in url.path.split("/")]
                if len(parts) == 5 and parts[1] == "series" and parts[3] == "occurrences":
                    return calendar.edit(parts[2], parts[4], self.read_json())
            raise Problem(404, "unknown route")

        def handle_method(self):
            try:
                status, body = self.dispatch()
            except Problem as exc:
                status, body = exc.status, {"error": str(exc)}
            except (ValueError, TypeError, OverflowError):
                status, body = 400, {"error": "invalid request"}
            except sqlite3.Error:
                status, body = 503, {"error": "calendar temporarily unavailable"}
            self.reply(status, body)

        do_GET = do_POST = do_PUT = handle_method

    return Handler


class CalendarHTTPServer(ThreadingHTTPServer):
    request_queue_size = 32


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--downstream-url")  # Track C harness passes this; no downstream used.
    settings = parser.parse_args()
    calendar = Calendar(settings.db)
    with CalendarHTTPServer((settings.host, settings.port), make_handler(calendar)) as server:
        server.serve_forever()
