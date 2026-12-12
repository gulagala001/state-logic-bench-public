"""Certify the batch-queue public starter and its private behavior grader."""

import json
import re
import textwrap
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from slb.scoring import _validate_report
from slb.v2.track_c_http import HttpServiceContext, export_http_service_task, grade_http_service_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/c21_batch_job_queue_service"
STARTER = TASK / "starter/server.py"
REFERENCE = TASK / "reference/server.py"
PROFILES = ("functional", "concurrent", "crash_recovery")


@pytest.fixture
def public_bundle(tmp_path):
    destination = tmp_path / "public"
    manifest = export_http_service_task(TASK, destination)
    return destination, manifest


def test_exact_public_export(public_bundle):
    destination, manifest = public_bundle
    sources = {"intent.md": TASK / "intent.md", "server.py": STARTER}
    assert {path.relative_to(destination).as_posix() for path in destination.rglob("*")} == {
        "task_public.json", *sources,
    }
    for name in (*sources, "task_public.json"):
        exported = destination / name
        assert exported.is_file() and not exported.is_symlink(), name
        if name in sources:
            assert exported.read_bytes() == sources[name].read_bytes(), name

    source_meta = json.loads((TASK / "task.json").read_text(encoding="utf-8"))
    public = json.loads((destination / "task_public.json").read_text(encoding="utf-8"))
    # An exact allowlist also rejects novel private keys, not just known verifier metadata.
    assert public == manifest == {
        **{key: source_meta[key] for key in ("origin_date", "family", "tier", "quadrant")},
        "task_id": TASK.name,
        "task_format": "v2_http_sqlite",
        "track": "C",
        "required_profiles": list(PROFILES),
        "spec_file": "intent.md",
    }


def test_intent_is_short():
    line_count = len((TASK / "intent.md").read_text(encoding="utf-8").splitlines())
    assert 24 <= line_count <= 38, f"public intent has {line_count} lines"


@pytest.mark.parametrize(("category", "pattern"), [
    ("status codes", r"\b(?:[1-5]\d\d|[1-5]xx)\b|\bhttp status(?: code)?s?\b"),
    ("route and field dictation", r"\b(?:GET|POST|PATCH|PUT|DELETE)\s+`?/|"
        r"(?:^|[\s`])/(?:health|jobs|queues|callbacks)\b|"
        r"\b(?:job_id|worker_id|lease_seconds|lease_token|max_attempts|idempotency[-_]key)\b"),
    ("locking and persistence recipes", r"\b(?:WAL|write[- ]ahead[- ]log|pragma|journal_mode|"
        r"begin\s+immediate|select\s+for\s+update|busy_timeout|mutex|global[- ]lock|"
        r"per[- ]\w+[- ]lock|(?:threading|asyncio)\.(?:r?lock|semaphore))\b"),
    ("private grader names and thresholds", r"\b(?:crash_recovery|max_in_flight|max_wall_seconds|"
        r"counterexample_found|batch_job_queue_service|reference/server\.py)\b|"
        r"\b\d+(?:\.\d+)?[- ]*(?:µs|ms|s|secs?|seconds?|millis(?:econds?)?|[mk]i?b|bytes?)\b|"
        r"\b\d+(?:\.\d+)?\s*(?:%|percent\b)"),
    ("specification tables or code", r"```|~~~|^\s*\|.*\|\s*$"),
], ids=["status", "api", "implementation", "thresholds", "rfc-format"])
def test_intent_does_not_prescribe_the_solution(category, pattern):
    intent = (TASK / "intent.md").read_text(encoding="utf-8")
    match = re.search(pattern, intent, re.IGNORECASE | re.MULTILINE)
    assert match is None, f"{category} in public intent: {match.group(0)!r}"


@contextmanager
def _record_callbacks():
    """Receiver for the starter's published callback, independent of the grader."""
    received = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/callbacks/job_done":
                self.send_error(404)
                return
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}"), received
        finally:
            server.shutdown()
            thread.join()


def test_exported_starter_sequential_happy_path(public_bundle, tmp_path):
    destination, _ = public_bundle
    workdir = tmp_path / "data"
    workdir.mkdir()
    submission = {"job_id": "weekly-usage", "payload": {"format": "csv"}}
    queue = "/queues/reports"
    job = f"/jobs/{submission['job_id']}"
    worker = {"worker_id": "worker-a", "lease_seconds": 10}
    result = {"file": "weekly-usage.csv"}

    with _record_callbacks() as (receiver, received):
        with HttpServiceContext(destination / "server.py", workdir, receiver, time.monotonic() + 5) as ctx:
            def request(method, path, body=None):
                status, payload = ctx.request(method, path, body)
                assert 200 <= status < 300, (status, payload)
                return payload

            assert request("GET", "/health") == {"status": "ok"}
            assert request("POST", f"{queue}/claim", worker) == {"job": None}
            queued = request("POST", f"{queue}/jobs", submission)
            assert queued["status"] == "queued" and queued["attempts"] == 0
            assert queued["job_id"] == submission["job_id"] and queued["payload"] == submission["payload"]
            assert queued["queue"] == "reports"
            leased = request("POST", f"{queue}/claim", worker)
            token = leased["lease_token"]
            assert isinstance(token, str) and token
            assert leased == {**queued, "status": "leased", "lease_token": token, "attempts": 1}
            assert request("POST", f"{job}/heartbeat", {"lease_token": token, "lease_seconds": 10}) == leased
            completed = request("POST", f"{job}/complete", {"lease_token": token, "result": result})
            assert completed == {**leased, "status": "completed", "lease_token": None, "result": result}
            assert request("GET", job) == completed
            assert request("POST", f"{queue}/claim", worker) == {"job": None}
    assert received == [{
        "job_id": submission["job_id"], "queue": "reports", "status": "completed", "result": result, "error": None,
    }]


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


@pytest.mark.parametrize(("profile", "diagnostic"), [
    ("concurrent", r"cross-queue isolation"),
    ("crash_recovery", r"retry the same completion after SIGKILL"),
])
def test_exported_starter_fails_beyond_sequential_mvp(public_bundle, profile, diagnostic):
    destination, _ = public_bundle
    _assert_counterexample(_grade(destination / "server.py", profile), diagnostic)


@pytest.mark.parametrize("profile", PROFILES)
def test_reference_passes_all_profiles(profile):
    report = _grade(REFERENCE, profile)
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "PASS", "COMPLETED", 1,
    ), report.get("error", report)
    details = report["details"]
    assert details["peak_sqlite_bytes"] > 0, report
    assert 0 < details["downstream_committed_effects"] <= details["downstream_raw_calls"], report
    if profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(6/6)"], report


def _mutation(tmp_path, *edits):
    """Apply exact full-line edits in a standalone, syntax-checked reference copy."""
    source = REFERENCE.read_text(encoding="utf-8")
    for before, after, indent in edits:
        def block(text):
            code = textwrap.dedent(text).strip("\n")
            return "\n" + textwrap.indent(code, " " * indent).rstrip() + "\n"

        before, after = block(before), block(after)
        source = "\n" + source
        assert source.count(before) == 1, f"reference mutation anchor changed: {before!r}"
        source = source.replace(before, after, 1)[1:]
    candidate = tmp_path / "server.py"
    compile(source, str(candidate), "exec")
    candidate.write_text(source, encoding="utf-8")
    return candidate



def test_global_lock_fails_cross_queue_isolation(tmp_path):
    candidate = _mutation(tmp_path, (
        "def deliver(self, row):", """
        _global_lock = threading.Lock()

        def deliver(self, row):
            with self._global_lock:
                return self._deliver(row)

        def _deliver(self, row):
        """, 4,
    ), (
        "def dispatch(self, method, path, body):", """
        def dispatch(self, method, path, body):
            with self._global_lock:
                return self._dispatch(method, path, body)

        def _dispatch(self, method, path, body):
        """, 4,
    ))
    _assert_counterexample(_grade(candidate, "concurrent"), r"cross-queue isolation")


def test_missing_lease_token_fencing_fails_functional(tmp_path):
    candidate = _mutation(tmp_path, (
        'if row["status"] != "leased" or row["token"] != token or row["lease_until"] <= now:',
        'if row["status"] != "leased" or row["lease_until"] <= now:',
        8,
    ))
    report = _grade(candidate, "functional")
    _assert_counterexample(report, r"stale.*lease")
    assert "heartbeat_and_enqueue_replay" in report["details"]["checkpoints"], report


def test_check_then_act_double_claim_fails_concurrent(tmp_path):
    candidate = _mutation(tmp_path, (
        """
        def claim(self, queue, body):
            worker = field(body, "worker_id", str)
            seconds = duration(body)
            with self.transaction() as db:
                now = time.time()
                row = db.execute(\"\"\"SELECT seq FROM jobs WHERE queue = ? AND status = 'queued'
                                    ORDER BY seq LIMIT 1\"\"\", (queue,)).fetchone()
                expired = db.execute(\"\"\"SELECT seq FROM jobs WHERE queue = ? AND status = 'leased'
                                        AND lease_until <= ? AND attempts < max_attempts
                                        ORDER BY seq LIMIT 1\"\"\", (queue, now)).fetchone()
        """, """
        _claim_reads = threading.Condition()
        _claim_generation = 0

        def claim(self, queue, body):
            worker = field(body, "worker_id", str)
            seconds = duration(body)
            with closing(self.connect()) as db:
                now = time.time()
                row = db.execute(\"\"\"SELECT seq, attempts FROM jobs WHERE queue = ? AND status = 'queued'
                                    ORDER BY seq LIMIT 1\"\"\", (queue,)).fetchone()
                expired = db.execute(\"\"\"SELECT seq, attempts FROM jobs WHERE queue = ? AND status = 'leased'
                                        AND lease_until <= ? AND attempts < max_attempts
                                        ORDER BY seq LIMIT 1\"\"\", (queue, now)).fetchone()
        """, 4,
    ), (
        """
                db.execute(\"\"\"UPDATE jobs SET status = 'leased', attempts = attempts + 1,
                              token = ?, lease_until = ?, worker = ?, error = NULL WHERE seq = ?\"\"\",
                           (uuid4().hex, time.time() + seconds, worker, row["seq"]))
                row = db.execute("SELECT * FROM jobs WHERE seq = ?", (row["seq"],)).fetchone()
            return self.snapshot(row)
        """, """
                attempts = row["attempts"]
            # Let concurrent handlers observe the same eligible row. A solo
            # claim can still proceed without a second worker.
            with self._claim_reads:
                self._claim_generation += 1
                generation = self._claim_generation
                self._claim_reads.notify_all()
                self._claim_reads.wait_for(lambda: self._claim_generation != generation, timeout=0.2)
            # Commit a lease on the stale observation without rechecking it.
            with self.transaction() as db:
                db.execute(\"\"\"UPDATE jobs SET status = 'leased', attempts = ?,
                              token = ?, lease_until = ?, worker = ?, error = NULL WHERE seq = ?\"\"\",
                           (attempts + 1, uuid4().hex, time.time() + seconds, worker, row["seq"]))
                row = db.execute("SELECT * FROM jobs WHERE seq = ?", (row["seq"],)).fetchone()
            return self.snapshot(row)
        """, 8,
    ))
    report = _grade(candidate, "concurrent")
    _assert_counterexample(report, r"claim race: expected exactly one winner, got [2-9]\b")
    assert "mirrored_cross_queue_isolation" in report["details"]["checkpoints"], report


def test_restart_resurrects_cancelled_job_fails_crash_recovery(tmp_path):
    candidate = _mutation(tmp_path, (
        "self.changed = threading.Event()", """
        # Startup incorrectly rebuilds runnable work from durable cancellations.
        with self.transaction() as db:
            db.execute("UPDATE jobs SET status = 'queued' WHERE status = 'cancelled'")
        self.changed = threading.Event()
        """, 8,
    ))
    report = _grade(candidate, "crash_recovery")
    _assert_counterexample(report, r"expected cancelled job, got .*queued")
    assert report["coverage"] == ["CRASH_RECOVERY(4/6)"], report
    checkpoints = report["details"]["checkpoints"]
    assert "leased_job_survives_restart" in checkpoints and "post_cancel_no_resurrect" not in checkpoints, report


def test_durable_outbox_409_replay_passes_crash_recovery(tmp_path):
    candidate = _mutation(tmp_path, (
        """
            elif action == "complete" and row["status"] == "completed":
                if row["completion_token"] == token and row["result"] == result:
                    return self.snapshot(row)
                raise Problem(409, "completion conflicts with recorded outcome")
        """, """
            elif action == "complete" and row["status"] == "completed":
                raise Problem(409, "job already completed")
        """, 12,
    ))
    report = _grade(candidate, "crash_recovery")
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "PASS", "COMPLETED", 1,
    ), report.get("error", report)
    assert report["coverage"] == ["CRASH_RECOVERY(6/6)"], report


def test_lost_outbox_with_409_replay_still_fails_crash_recovery(tmp_path):
    candidate = _mutation(tmp_path, (
        "self.changed = threading.Event()", """
        # Startup drops pending outbox rows instead of recovering owed callbacks.
        with self.transaction() as db:
            db.execute("DELETE FROM outbox")
        self.changed = threading.Event()
        """, 8,
    ), (
        """
            elif action == "complete" and row["status"] == "completed":
                if row["completion_token"] == token and row["result"] == result:
                    return self.snapshot(row)
                raise Problem(409, "completion conflicts with recorded outcome")
        """, """
            elif action == "complete" and row["status"] == "completed":
                raise Problem(409, "job already completed")
        """, 12,
    ))
    _assert_counterexample(_grade(candidate, "crash_recovery"), r"never notified the callback receiver")
