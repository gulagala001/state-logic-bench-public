"""Exercise the public starter and certify the private subagent HTTP grader."""

import json
import re
import textwrap
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from slb.scoring import _validate_report
from slb.v2.track_c_http import HttpServiceContext, export_http_service_task, grade_http_service_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/c21_subagent_runtime_service"
STARTER = TASK / "starter/server.py"
REFERENCE = TASK / "reference/server.py"
PROFILES = ("functional", "concurrent", "crash_recovery")


def test_exact_public_export(tmp_path):
    destination = tmp_path / "public"
    manifest = export_http_service_task(TASK, destination)
    sources = {"intent.md": TASK / "intent.md", "server.py": STARTER}
    assert {path.relative_to(destination).as_posix() for path in destination.rglob("*")} == {
        "task_public.json", *sources,
    }
    for name, original in sources.items():
        assert (destination / name).read_bytes() == original.read_bytes(), name

    public = json.loads((destination / "task_public.json").read_text(encoding="utf-8"))
    assert public == manifest
    assert public["track"] == "C" and public["task_id"] == TASK.name
    assert public["spec_file"] == "intent.md"
    assert public["required_profiles"] == list(PROFILES)
    assert {"http_service_spec", "max_wall_seconds", "private_anchor"}.isdisjoint(public)


@pytest.mark.parametrize("category, pattern", [
    ("status-code prescription", r"\b(?:[1-5][0-9]{2}|[1-5]xx)\b|\bhttp status(?: code)?s?\b"),
    ("route and field dictation", r"\b(?:GET|POST|PATCH|PUT|DELETE)\s+`?/|"
        r"(?:^|[\s`])/(?:health|sessions?|tasks?|reports?|subagent)\b|"
        r"\b(?:idempotency[-_]key|session_id|task_id|report_id)\b"),
    ("locking and persistence recipe", r"\b(?:WAL|write[- ]ahead[- ]log|journal_mode|pragma|mutex|"
        r"begin\s+immediate|select\s+for\s+update|global[- ]lock|per[- ]\w+[- ]lock|"
        r"(?:threading|asyncio)\.(?:r?lock|semaphore))\b"),
    ("private profile or thresholds", r"\b(?:max_in_flight|crash_recovery|wall_seconds|"
        r"counterexample_found|subagent_runtime|reference/server\.py)\b|"
        r"\b\d+(?:\.\d+)?[- ]*(?:µs|ms|s|secs?|seconds?|millis(?:econds?)?|mib|kib|bytes?)\b|"
        r"\b\d+(?:\.\d+)?\s*(?:%|percent\b)"),
    ("specification tables or code", r"```|^\s*\|.*\|\s*$"),
], ids=["status", "api", "implementation", "thresholds", "rfc-format"])
def test_intent_is_not_an_rfc(category, pattern):
    intent = (TASK / "intent.md").read_text(encoding="utf-8")
    line_count = len(intent.splitlines())
    assert 20 <= line_count <= 38, f"public intent has {line_count} lines"
    match = re.search(pattern, intent, re.IGNORECASE | re.MULTILINE)
    assert match is None, f"{category} in public intent: {match.group(0)!r}"


@contextmanager
def _completed_worker():
    """Tiny independent HTTP worker; it does not use the grading plugin."""
    calls = []
    output = "Library opens at nine on Saturday."
    encoded = json.dumps({"status": "completed", "output": output}).encode()

    class Worker(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/subagent/execute":
                self.send_error(404)
                return
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(data)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Worker) as server:
        server.url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server, calls, output
        finally:
            server.shutdown()
            thread.join()


def test_exported_starter_sequential_happy_path(tmp_path):
    destination = tmp_path / "public"
    export_http_service_task(TASK, destination)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    session_id = "research"
    task = {"task_id": "library-hours", "topic": "library", "instruction": "Find Saturday opening times."}
    base = f"/sessions/{session_id}"

    with _completed_worker() as (worker, calls, output):
        with HttpServiceContext(destination / "server.py", data_dir, worker, time.monotonic() + 5) as ctx:
            def request(method, url, body=None):
                status, payload = ctx.request(method, url, body)
                assert 200 <= status < 300, (status, payload)
                return payload

            assert request("GET", "/health")["status"] == "ok"
            assert request("GET", base) == {"session_id": session_id, "tasks": [], "unread_reports": []}
            request("POST", f"{base}/tasks", task)
            done = request("GET", base)
            completed, = done["tasks"]
            assert completed["task_id"] == task["task_id"]
            assert completed["status"] == "completed" and completed["result"] == output
            report, = done["unread_reports"]
            assert report["task_id"] == task["task_id"]
            assert report["kind"] == "completed" and report["summary"] == output
            assert report["acked"] is False
            assert request("GET", base) == done  # Reading doesn't consume the report.
            request("POST", f"{base}/reports/{report['report_id']}/ack")
            assert request("GET", base) == {**done, "unread_reports": []}
        assert calls == [{**task, "session_id": session_id}]


def _grade(candidate, profile):
    report = grade_http_service_task(TASK, candidate, profile=profile)
    assert report["task_id"] == TASK.name, report
    assert report["track"] == "C" and report["task_format"] == "v2_http_sqlite", report
    assert report["http_profile"] == profile, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert report["official_eligible"] is False, report
    _validate_report(report, 1)
    return report


def _assert_counterexample(report, diagnostic):
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0,
    ), report.get("error", report)
    assert re.search(diagnostic, report["error"], re.IGNORECASE), report["error"]


@pytest.mark.parametrize("profile", PROFILES)
def test_reference_passes_all_profiles(profile):
    report = _grade(REFERENCE, profile)
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "PASS", "COMPLETED", 1,
    ), report.get("error", report)
    details = report["details"]
    checkpoints = set(details["checkpoints"])
    if profile == "functional":
        assert checkpoints >= {"functional_dispatch_and_replay", "functional_reports_and_sessions",
                               "functional_clarification", "functional_worker_failure"}, report
    elif profile == "concurrent":
        assert checkpoints >= {"mirrored_cross_session_isolation", "concurrent_duplicate_storm",
                               "concurrent_cancel_completion_race", "concurrent_progress_quota"}, report
    else:
        assert checkpoints >= {"pre_downstream", "post_downstream_pre_ack", "downstream_500_retry",
                               "post_ack_unread_report", "post_cancel_no_resurrect", "post_recovery_isolation"}, report
    assert details["peak_sqlite_bytes"] > 0, report
    assert 0 < details["downstream_committed_effects"] <= details["downstream_raw_calls"], report


@pytest.mark.parametrize(("profile", "diagnostic"), [
    ("concurrent", r"cross-session isolation"),
    ("crash_recovery", r"unread report|not durable"),
])
def test_starter_fails_beyond_sequential_mvp(profile, diagnostic):
    report = _grade(STARTER, profile)
    _assert_counterexample(report, diagnostic)
    assert report["details"]["downstream_committed_effects"] > 0, report


def _mutation(tmp_path, before, after, *, indent):
    """Make one checked source change in a temporary copy of the reference."""
    def block(text):
        return textwrap.indent(textwrap.dedent(text).strip("\n"), " " * indent).rstrip()

    source = REFERENCE.read_text(encoding="utf-8")
    before, after = block(before), block(after)
    source, before = "\n" + source, "\n" + before  # Anchor at the expected indentation.
    assert source.count(before) == 1, f"reference mutation anchor changed: {before!r}"
    mutated = source.replace(before, "\n" + after, 1)[1:]
    candidate = tmp_path / "server.py"
    compile(mutated, str(candidate), "exec")  # never count a broken fixture as a killed mutant
    candidate.write_text(mutated, encoding="utf-8")
    return candidate


def test_global_worker_lock_fails_cross_session_isolation(tmp_path):
    candidate = _mutation(tmp_path, "def call(self, op):", """
        _call_lock = threading.Lock()

        def call(self, op):
            with self._call_lock:
                return self._call(op)

        def _call(self, op):
    """, indent=4)
    _assert_counterexample(_grade(candidate, "concurrent"), r"cross-session isolation")


def test_completed_replay_with_extra_raw_worker_call_fails(tmp_path):
    candidate = _mutation(tmp_path, """
            elif row["status"] == "failed" and row["answer"] is None:
                self.start_work(db, task_id, "execute", None)
            result = snapshot(self.find_task(db, session_id, task_id))
        self.wake.set()
        return result
    """, """
            elif row["status"] == "failed" and row["answer"] is None:
                self.start_work(db, task_id, "execute", None)
            result = snapshot(self.find_task(db, session_id, task_id))
        # A faulty replay path retains the same worker key, so its duplicate
        # call is deduplicated by the worker and leaves public state unchanged.
        if result["status"] == "completed":
            self.worker.call(Operation(task_id, session_id, topic, instruction, None, 0, "execute", 0))
        self.wake.set()
        return result
    """, indent=8)
    report = _grade(candidate, "functional")
    _assert_counterexample(report, r"re-executed")
    details = report["details"]
    assert details["downstream_raw_calls"] > details["downstream_committed_effects"] > 0, report


def test_volatile_inbox_fails_after_sigkill(tmp_path):
    candidate = _mutation(tmp_path, "self.keeper.executescript(SCHEMA)", """
        self.keeper.executescript(SCHEMA)
        # Model unread deliveries that live only until this process restarts.
        # Accepted tasks and acknowledged report receipts remain intact.
        self.keeper.execute("DELETE FROM reports WHERE acknowledged = 0")
    """, indent=12)
    report = _grade(candidate, "crash_recovery")
    _assert_counterexample(report, r"unread report")
    checkpoints = report["details"]["checkpoints"]
    assert "downstream_500_retry" in checkpoints and "post_ack_unread_report" not in checkpoints, report


def test_blunt_concurrency_rejection_fails_burst_progress(tmp_path):
    insert = '    db.execute("""INSERT INTO tasks'
    candidate = _mutation(tmp_path, "if row is None:\n" + insert, textwrap.dedent("""
        if row is None:
            # Cap admission instead of queueing distinct operations under load.
            running = db.execute("SELECT count(*) FROM tasks WHERE status = 'running'").fetchone()[0]
            if running >= 2:
                raise Problem(429, "too much work in flight")
    """).strip("\n") + "\n" + insert, indent=12)
    report = _grade(candidate, "concurrent")
    _assert_counterexample(report, r"burst progress")
    assert "mirrored_cross_session_isolation" in report["details"]["checkpoints"], report


def test_grader_accepts_alternate_mutation_status_codes(tmp_path):
    candidate = _mutation(tmp_path, "self.reply(*result)", """
        if self.command == "POST":
            code = result[0]
            if 400 <= code < 500:
                return self.reply(422, result[1])
            if self.path.endswith("/ack") and 200 <= code < 300:
                self.send_response(204)
                self.end_headers()
                return
        self.reply(*result)
    """, indent=8)
    report = _grade(candidate, "functional")
    assert report["verdict"] == "PASS", report.get("error", report)
