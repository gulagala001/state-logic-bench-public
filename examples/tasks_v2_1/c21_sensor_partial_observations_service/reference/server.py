"""Independent reference using an atomic SQLite transaction for each report."""
import argparse
from contextlib import closing
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import sqlite3
from urllib.parse import parse_qs, unquote, urlsplit

MAX_TIME = 2**63 - 2
MAX_BODY = 64 * 1024


def key(text):
    return isinstance(text, str) and 0 < len(text) <= 128 and "\x00" not in text


def finite(value):
    return type(value) is int and -(2**63) <= value <= 2**63 - 1 or (
        type(value) is float and math.isfinite(value)
    )


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


class Conflict(ValueError):
    pass


class Store:
    def __init__(self, filename):
        self.filename = filename
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS fields (
                    series TEXT NOT NULL, clock INTEGER NOT NULL,
                    name TEXT NOT NULL, value TEXT NOT NULL,
                    PRIMARY KEY (series, clock, name)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS receipts (
                    series TEXT NOT NULL, report_id TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (series, report_id)
                ) WITHOUT ROWID;
            """)

    def connect(self):
        db = sqlite3.connect(self.filename, timeout=1.25)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def put(self, series, clock, fields, report_id):
        payload = canonical({"time": clock, "fields": fields})
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM receipts WHERE series=? AND report_id=?",
                             (series, report_id)).fetchone()
            if row is not None:
                if row[0] != payload:
                    raise Conflict("report ID belongs to different readings")
                return False
            db.executemany(
                """INSERT INTO fields(series, clock, name, value) VALUES (?,?,?,?)
                   ON CONFLICT(series,clock,name) DO UPDATE SET value=excluded.value""",
                ((series, clock, name, canonical(value)) for name, value in fields.items()),
            )
            db.execute("INSERT INTO receipts VALUES (?,?,?)", (series, report_id, payload))
        return True

    def history(self, series, start, end):
        with closing(self.connect()) as db:
            rows = db.execute(
                """SELECT clock, name, value FROM fields
                   WHERE series=? AND clock>=? AND clock<? ORDER BY clock, name""",
                (series, start, end),
            )
            points = {}
            for clock, name, raw in rows:
                points.setdefault(clock, {})[name] = json.loads(raw)
        return [{"time": clock, "fields": values} for clock, values in points.items()]


class SensorServer(ThreadingHTTPServer):
    request_queue_size = 32


class SensorHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, store):
        self.store = store
        super().__init__(*args)

    def reply(self, status, body):
        payload = canonical(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def target(self):
        target = urlsplit(self.path)
        parts = target.path.split("/")
        if len(parts) != 4 or parts[1] != "series" or parts[3] != "points":
            return None, {}
        series = unquote(parts[2], errors="strict")
        return (series if key(series) else None), parse_qs(target.query, keep_blank_values=True)

    def do_GET(self):
        try:
            if self.path == "/health":
                return self.reply(200, {"status": "ok"})
            series, query = self.target()
            if series is None:
                return self.reply(404, {"error": "unknown path"})
            start = int(query.get("start", ["0"])[0])
            # The default includes the largest valid submitted sample time.
            end = int(query.get("end", [str(MAX_TIME + 1)])[0])
            if not 0 <= start <= end <= MAX_TIME + 1:
                raise ValueError("invalid time window")
            points = self.store.history(series, start, end)
        except ValueError:
            return self.reply(400, {"error": "invalid history request"})
        except sqlite3.Error:
            return self.reply(503, {"error": "storage unavailable"})
        self.reply(200, {"series": series, "points": points})

    def do_POST(self):
        try:
            series, _ = self.target()
            if series is None:
                return self.reply(404, {"error": "unknown path"})
            count = int(self.headers.get("Content-Length", "0"))
            if not 0 < count <= MAX_BODY:
                raise ValueError("invalid body length")
            report = json.loads(self.rfile.read(count))
            clock, fields, report_id = report["time"], report["fields"], report["report_id"]
            if (type(clock) is not int or not 0 <= clock <= MAX_TIME or not key(report_id)
                or not isinstance(fields, dict) or not 0 < len(fields) <= 256
                or any(not key(name) or not finite(value) for name, value in fields.items())):
                raise ValueError("invalid report")
            created = self.store.put(series, clock, fields, report_id)
        except Conflict:
            return self.reply(409, {"error": "report ID belongs to different readings"})
        except (ValueError, KeyError, TypeError):
            return self.reply(400, {"error": "invalid report"})
        except sqlite3.Error:
            return self.reply(503, {"error": "storage unavailable"})
        self.reply(201 if created else 200, {"accepted": True})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--downstream-url", default="")
    args = parser.parse_args()
    store = Store(args.db)
    with SensorServer((args.host, args.port), partial(SensorHandler, store=store)) as server:
        server.serve_forever()
