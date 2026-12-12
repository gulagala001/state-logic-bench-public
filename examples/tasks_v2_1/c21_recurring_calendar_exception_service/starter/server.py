"""Small local prototype; the client uses the routes and shapes below."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo


series = {}
changes = {}


def instant(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("include an offset")
    return result.astimezone(UTC)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        wire = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(wire)))
        self.end_headers()
        self.wfile.write(wire)

    def body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 16384:
            raise ValueError("invalid body size")
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise ValueError("expected an object")
        return data

    def do_POST(self):
        if self.path != "/series":
            return self.reply(404, {"error": "unknown route"})
        try:
            data = self.body()
            # A series has id, title, tzid, local_start, count.
            when = datetime.fromisoformat(data["local_start"])
            if when.tzinfo is not None or not 1 <= data["count"] <= 520:
                raise ValueError("invalid weekly series")
            ZoneInfo(data["tzid"])
            series[data["id"]] = data
            return self.reply(201, {"id": data["id"]})
        except (KeyError, ValueError, TypeError):
            return self.reply(400, {"error": "invalid series"})

    def do_PUT(self):
        parts = [unquote(part) for part in urlsplit(self.path).path.split("/")]
        if len(parts) != 5 or parts[1] != "series" or parts[3] != "occurrences":
            return self.reply(404, {"error": "unknown route"})
        try:
            data = self.body()
            series[parts[2]]
            # Edit one listed occurrence by its occurrence_id.
            # The edit either has start (an offset date-time) or cancelled (true).
            changes[parts[2], parts[4]] = (
                None if data.get("cancelled") is True else instant(data["start"])
            )
            return self.reply(200, {"occurrence_id": parts[4]})
        except (KeyError, ValueError, TypeError):
            return self.reply(400, {"error": "invalid edit"})

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/health":
            return self.reply(200, {"status": "ok"})
        if url.path != "/occurrences":
            return self.reply(404, {"error": "unknown route"})
        try:
            query = parse_qs(url.query)
            lo, hi = instant(query["from"][0]), instant(query["until"][0])
            out = []
            for key, data in series.items():
                zone = ZoneInfo(data["tzid"])
                first = datetime.fromisoformat(data["local_start"])
                base = first.replace(tzinfo=zone).astimezone(UTC)
                for index in range(data["count"]):
                    offset = timedelta(weeks=index)
                    token = (first + offset).isoformat(timespec="minutes")
                    effective = changes.get((key, token), base + offset)
                    if effective is not None and lo <= effective < hi:
                        out.append({"series_id": key, "occurrence_id": token,
                                    "title": data["title"],
                                    "start": effective.astimezone(zone).isoformat()})
            out.sort(key=lambda row: instant(row["start"]))
            return self.reply(200, {"occurrences": out})
        except (KeyError, ValueError, TypeError, OverflowError):
            return self.reply(400, {"error": "invalid window"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db")
    parser.add_argument("--downstream-url")
    settings = parser.parse_args()
    with HTTPServer((settings.host, settings.port), Handler) as server:
        server.serve_forever()
