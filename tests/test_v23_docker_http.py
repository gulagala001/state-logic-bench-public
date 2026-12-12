"""Exercise fail-closed HTTP fallback policy and the isolated relay boundary."""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from slb.sandbox import SandboxConfig, build_docker_client_env, check_docker_available
from slb.v2.track_c_http import grade_http_service_task

_TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/c21_notification_inbox_service"


@pytest.mark.parametrize("mode", ["missing_docker", "network_allowed"])
def test_docker_http_does_not_fall_back_to_host(tmp_path, mode):
    marker = tmp_path / "candidate-ran-on-host"
    candidate = tmp_path / "server.py"
    candidate.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    if mode == "missing_docker":
        sandbox = SandboxConfig(mode="docker", docker_bin=str(tmp_path / "no-docker"))
    else:
        sandbox = SandboxConfig(mode="docker", network_none=False)
    report = grade_http_service_task(_TASK, candidate, sandbox=sandbox)
    assert report["verdict"] == "INCONCLUSIVE", report
    assert report["termination_reason"] == "INFRA_ERROR", report
    assert report["official_eligible"] is False, report
    assert not marker.exists()


def _sandbox(image):
    config = SandboxConfig(mode="docker", image=image)
    available, detail = check_docker_available(config)
    if available:
        proc = subprocess.run([config.docker_bin, "image", "inspect", config.image],
                              env=build_docker_client_env(), capture_output=True, text=True, timeout=10)
        available, detail = proc.returncode == 0, proc.stderr.strip()
    if not available:
        if os.environ.get("SLB_REQUIRE_DOCKER_E2E") == "1":
            pytest.fail(detail)
        pytest.skip(detail)
    return config


@pytest.fixture(scope="module")
def python_sandbox():
    return _sandbox("python:3.12-slim")


@pytest.fixture(scope="module")
def multilang_sandbox():
    return _sandbox("slb-multilang:2027")


def test_relay_is_docker_only_and_does_not_share_control_descriptors(python_sandbox, monkeypatch, tmp_path):
    import slb.http_services

    class Probe:
        def functional(self, ctx):
            status, body = ctx.request("GET", "/probe")
            assert (status, body) == (200, {"interfaces": ["lo"], "stdio_protected": True})
            ctx.checkpoint("isolated_http")

    monkeypatch.setattr(slb.http_services, "get_http_service", lambda _: Probe())
    candidate = tmp_path / "server.py"
    candidate.write_text("""import argparse
import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

parser = argparse.ArgumentParser()
for name in ('host', 'port', 'db', 'downstream-url'):
    parser.add_argument('--' + name, required=True)
args = parser.parse_args()
con = sqlite3.connect(args.db)
con.execute('create table boot (stamp integer)')
con.close()

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        protected = True
        for name, mode in [('0', os.O_RDONLY), ('1', os.O_WRONLY)]:
            try:
                fd = os.open('/proc/1/fd/' + name, mode | os.O_NONBLOCK)
            except PermissionError:
                pass
            else:
                os.close(fd)
                protected = False
        payload = json.dumps({'interfaces': sorted(os.listdir('/sys/class/net')),
                              'stdio_protected': protected}).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

ThreadingHTTPServer((args.host, int(args.port)), Handler).serve_forever()
""")
    report = grade_http_service_task(_TASK, candidate, sandbox=python_sandbox)
    assert (report["verdict"], report["official_eligible"]) == ("PASS", True), report
    assert report["details"]["checkpoints"] == ["isolated_http"], report


def test_docker_http_deadline_disables_official_eligibility_when_overridden(python_sandbox, tmp_path, monkeypatch):
    from slb.sandbox import generate_container_name
    from slb.v2 import track_c_http

    name = generate_container_name("slb-test-http-deadline")
    monkeypatch.setattr(track_c_http, "generate_container_name", lambda _: name)
    candidate = tmp_path / "server.py"
    candidate.write_text("import time\ntime.sleep(120)\n")
    report = grade_http_service_task(_TASK, candidate, max_wall_seconds=4, sandbox=python_sandbox)
    assert (report["verdict"], report["termination_reason"]) == ("FAIL", "CANDIDATE_DEADLINE_VIOLATION"), report
    assert report["official_eligible"] is False, report
    residual = subprocess.run([python_sandbox.docker_bin, "ps", "-aq", "--filter", f"name=^/{name}$"],
                              env=build_docker_client_env(), capture_output=True, text=True, timeout=10, check=True)
    assert not residual.stdout.strip()


_SERVICE_TS = """import fs from 'node:fs';
import http from 'node:http';
const args = process.argv.slice(2);
const option = (key: string): string => args[args.indexOf(key) + 1];
fs.writeFileSync(option('--db'), Buffer.from(DB_BYTES));
http.createServer((req, res) => {
    res.setHeader('Content-Type', 'application/json');
    res.end('{"runtime":"typescript"}');
}).listen(Number(option('--port')), option('--host'));
"""

_SERVICE_GO = """package main
import ("flag"; "net/http"; "os")
func main() {
    host := flag.String("host", "", "")
    port := flag.String("port", "", "")
    db := flag.String("db", "", "")
    flag.String("downstream-url", "", "")
    flag.Parse()
    if err := os.WriteFile(*db, []byte(DB_BYTES), 0600); err != nil { panic(err) }
    http.HandleFunc("/", func(w http.ResponseWriter, _ *http.Request) {
        w.Header().Set("Content-Type", "application/json")
        w.Write([]byte(`{"runtime":"go"}`))
    })
    if err := http.ListenAndServe(*host + ":" + *port, nil); err != nil { panic(err) }
}
"""

_SERVICE_RS = """use std::{env, fs, io::{BufRead, BufReader, Write}, net::TcpListener};
fn main() -> std::io::Result<()> {
    let args: Vec<_> = env::args().collect();
    let get = |k: &str| &args[args.iter().position(|v| v == k).unwrap() + 1];
    fs::write(get("--db"), DB_BYTES)?;
    let listener = TcpListener::bind(format!("{}:{}", get("--host"), get("--port")))?;
    for mut stream in listener.incoming().flatten() {
        for line in BufReader::new(&stream).lines().map_while(Result::ok) {
            if line.is_empty() { break; }
        }
        let body = r#"{"runtime":"rust"}"#;
        let _ = write!(stream, "HTTP/1.1 200 OK\\r\\nContent-Length: {}\\r\\nConnection: close\\r\\n\\r\\n{}", body.len(), body);
    }
    Ok(())
}
"""


@pytest.mark.parametrize(("suffix", "runtime", "source", "literal"), [
    ("ts", "typescript", _SERVICE_TS, "[{bytes}]"),
    ("go", "go", _SERVICE_GO, "[]byte{{{bytes}}}"),
    ("rs", "rust", _SERVICE_RS, "&[{bytes}]"),
])
def test_explicit_docker_http_entrypoints(multilang_sandbox, tmp_path, monkeypatch,
                                          suffix, runtime, source, literal):
    import slb.http_services

    class Probe:
        def functional(self, ctx):
            assert ctx.request("GET", "/probe") == (200, {"runtime": runtime})

    monkeypatch.setattr(slb.http_services, "get_http_service", lambda _: Probe())
    # This isolates runtime/transport testing from language-specific DB packages.
    db = tmp_path / "template.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA page_size=512")
        conn.execute("CREATE TABLE service (stamp INTEGER)")
    bytes_literal = literal.format(bytes=",".join(map(str, db.read_bytes())))
    candidate = tmp_path / f"entrypoint.{suffix}"
    candidate.write_text(source.replace("DB_BYTES", bytes_literal))
    report = grade_http_service_task(_TASK, candidate, sandbox=multilang_sandbox)
    assert (report["verdict"], report["official_eligible"]) == ("PASS", True), report
