"""Original working single-device prototype."""
import argparse
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

points = {}


class SensorHandler(BaseHTTPRequestHandler):
    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def series(self):
        path = urlsplit(self.path).path.split("/")
        if len(path) == 4 and path[1] == "series" and path[3] == "points":
            return unquote(path[2])
        return None

    def do_GET(self):
        if self.path == "/health":
            return self.reply(200, {"status": "ok"})
        if (series := self.series()) is None:
            return self.reply(404, {"error": "unknown path"})
        query = parse_qs(urlsplit(self.path).query)
        try:
            start = int(query.get("start", ["0"])[0])
            end = int(query.get("end", [str(2**63)])[0])
        except ValueError:
            return self.reply(400, {"error": "invalid time window"})
        history = [{"time": clock, "fields": fields} for (device, clock), fields
                   in sorted(points.items()) if device == series and start <= clock < end]
        self.reply(200, {"series": series, "points": history})

    def do_POST(self):
        if (series := self.series()) is None:
            return self.reply(404, {"error": "unknown path"})
        try:
            report = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            clock, fields, report_id = report["time"], report["fields"], report["report_id"]
            if type(clock) is not int or not isinstance(fields, dict) or not isinstance(report_id, str):
                raise ValueError("invalid report")
        except (ValueError, KeyError, TypeError):
            return self.reply(400, {"error": "invalid report"})
        points[series, clock] = fields
        self.reply(201, {"accepted": True})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--downstream-url", default="")
    args = parser.parse_args()
    with HTTPServer((args.host, args.port), SensorHandler) as server:
        server.serve_forever()
