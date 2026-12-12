"""Public export, offline profile certification, and negative controls."""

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


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/c21_schema_migration_runner_service"
STARTER = TASK / "starter/server.py"
REFERENCE = TASK / "reference/server.py"
PROFILES = ("functional", "concurrent", "crash_recovery")
CHECKPOINTS = {
    "functional": (
        "ordered_history_and_checksum_drift", "transient_retry_and_no_skips",
        "permanent_rejection_and_correction", "lost_receipt_reconciliation",
    ),
    "concurrent": (
        "mirrored_cross_database_isolation", "concurrent_duplicate_storm", "same_database_execution_order",
    ),
    "crash_recovery": (
        "before_ddl_commit", "after_ddl_commit_before_receipt", "after_transient_failure",
        "after_lost_receipt_and_retry_outage", "after_applied_ack", "after_permanent_rejection",
    ),
}


def test_exact_public_export(tmp_path):
    destination = tmp_path / "public"
    manifest = export_http_service_task(TASK, destination)
    assert {entry.relative_to(destination).as_posix() for entry in destination.rglob("*")} == {
        "intent.md", "server.py", "task_public.json",
    }
    assert (destination / "server.py").read_bytes() == STARTER.read_bytes()
    assert (destination / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()
    public = json.loads((destination / "task_public.json").read_text())
    assert public == manifest == {
        "task_format": "v2_http_sqlite",
        "track": "C",
        "task_id": TASK.name,
        "origin_date": "2026-11-26",
        "family": "schema_migration_runner_service",
        "tier": 3,
        "quadrant": "system_tools_lang",
        "required_profiles": list(PROFILES),
        "spec_file": "intent.md",
    }


@pytest.mark.parametrize("pattern", [
    r"\b(?:[1-5][0-9]{2}|[1-5]xx|http status(?: code)?s?)\b",
    r"\b(?:GET|POST|PATCH|PUT|DELETE)\s+`?/|\bidempotency[-_ ]key\b",
    r"\b(?:WAL|write[- ]ahead[- ]log|journal_mode|pragma|mutex|begin\s+immediate|"
    r"select\s+for\s+update|global[- ]lock|per[- ]\w+[- ]lock)\b",
    r"\b(?:max_in_flight|crash_recovery|wall_seconds|peak_sqlite_bytes|reference/server\.py)\b|"
    r"\b\d+(?:\.\d+)?[- ]*(?:µs|ms|s|secs?|seconds?|millis(?:econds?)?|[km]i?b|bytes?)\b",
    r"```|^\s*\|.*\|\s*$",
], ids=["status-codes", "wire-recipes", "locking-recipes", "thresholds", "rfc-format"])
def test_intent_has_no_rfc_or_grader_spoilers(pattern):
    intent = (TASK / "intent.md").read_text()
    assert 28 <= len(intent.splitlines()) <= 36
    match = re.search(pattern, intent, flags=re.IGNORECASE | re.MULTILINE)
    assert match is None, match.group() if match else None


@contextmanager
def _happy_path_gateway():
    """Independent minimal HTTP fixture for evaluating the exported starter."""
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, body))
            wire = json.dumps({"receipt": f"ddl-{body['version']}"}).encode()
            self.send_response(200 if self.path == "/ddl/apply" else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.url = f"http://127.0.0.1:{server.server_port}"
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            yield server, calls
        finally:
            server.shutdown()
            worker.join()


def test_exported_starter_applies_migrations(tmp_path):
    public = tmp_path / "public"
    export_http_service_task(TASK, public)
    route = "/databases/inventory/migrations"
    body = {"version": 7, "checksum": "release-007", "script": "CREATE TABLE stock (id INTEGER);"}
    with _happy_path_gateway() as (gateway, calls):
        with HttpServiceContext(public / "server.py", tmp_path, gateway, time.monotonic() + 5) as ctx:
            assert ctx.request("GET", "/health") == (200, {"status": "ok"})
            status, row = ctx.request("POST", route, body)
            assert 200 <= status < 300
            assert row == {"version": 7, "checksum": "release-007", "status": "applied", "receipt": "ddl-7"}
            assert ctx.request("GET", route) == (200, {"database": "inventory", "migrations": [row]})
            assert ctx.request("POST", route, body) == (200, row)
        assert calls == [("/ddl/apply", body | {"database": "inventory"})]


def _grade(candidate, profile):
    report = grade_http_service_task(TASK, candidate, profile=profile)
    assert report["task_id"] == TASK.name and report["track"] == "C", report
    assert report["http_profile"] == profile and report["official_eligible"] is False, report
    _validate_report(report, 1)
    return report


def _assert_counterexample(report, diagnostic):
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0,
    ), report
    assert re.search(diagnostic, report["error"], re.IGNORECASE), report


@pytest.mark.parametrize("profile", PROFILES)
def test_reference_passes_all_profiles(profile):
    report = _grade(REFERENCE, profile)
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    details = report["details"]
    assert tuple(details["checkpoints"]) == CHECKPOINTS[profile], report
    assert details["peak_sqlite_bytes"] > 0
    assert 0 < details["downstream_committed_effects"] <= details["downstream_raw_calls"]
    if profile == "concurrent":
        assert set(details["isolation"]) == {"a_to_b", "b_to_a"}
        for timing in details["isolation"].values():
            assert 0 <= timing["read_seconds"] <= timing["read_and_completion_seconds"] < timing["delay_seconds"]
    if profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(6/6)"]


@pytest.mark.parametrize(("profile", "diagnostic"), [
    ("functional", "checksum drift.*expected client rejection"),
    ("concurrent", "cross-database isolation"),
    ("crash_recovery", "history lost registered version"),
])
def test_starter_fails_beyond_the_happy_path(profile, diagnostic):
    report = _grade(STARTER, profile)
    _assert_counterexample(report, diagnostic)
    assert report["details"]["downstream_raw_calls"] > 0, report


def _mutate(tmp_path, *edits):
    """Make targeted mutations without patching the black-box grader."""
    def block(text, indent):
        return "\n" + textwrap.indent(textwrap.dedent(text).strip("\n"), " " * indent) + "\n"

    source = REFERENCE.read_text()
    for before, after, indent in edits:
        anchor = block(before, indent)
        assert source.count(anchor) == 1, f"reference mutation anchor changed: {anchor!r}"
        source = source.replace(anchor, block(after, indent), 1)
    candidate = tmp_path / "server.py"
    compile(source, str(candidate), "exec")
    candidate.write_text(source)
    return candidate


def test_version_only_replay_misses_checksum_drift(tmp_path):
    mutant = _mutate(tmp_path, ('''
        if row["checksum"] != checksum:
            raise Problem(409, "checksum drift for an applied version")
    ''', "", 16))
    _assert_counterexample(_grade(mutant, "functional"), "checksum drift.*expected client rejection")


def test_comparing_scripts_instead_of_checksums_misses_manifest_drift(tmp_path):
    mutant = _mutate(tmp_path, (
        'if row["checksum"] != checksum:', 'if row["script"] != script:', 16,
    ))
    _assert_counterexample(_grade(mutant, "functional"), "checksum drift without a script edit")


def test_early_apply_marker_lies_if_killed_before_ddl(tmp_path):
    mutant = _mutate(tmp_path, (
        'self.record(db, database, version, "unknown")',
        'self.record(db, database, version, "applied", receipt="awaiting confirmation")', 8,
    ))
    report = _grade(mutant, "crash_recovery")
    _assert_counterexample(report, "expected 1 DDL effects.*got 0")
    assert report["coverage"] == ["CRASH_RECOVERY(0/6)"]


def test_global_gateway_lock_blocks_another_database(tmp_path):
    mutant = _mutate(tmp_path, ("def apply(self, payload):", '''
        gateway_lock = threading.Lock()

        def apply(self, payload):
            with self.gateway_lock:
                return self.serialized_apply(payload)

        def serialized_apply(self, payload):
    ''', 4))
    _assert_counterexample(_grade(mutant, "concurrent"), r"cross-database isolation failed \(a_to_b\)")


def test_in_memory_history_works_until_sigkill(tmp_path):
    mutant = _mutate(tmp_path, ('''
        self.target_locks = WeakValueDictionary()
        with closing(self.connect()) as db:
    ''', '''
        self.target_locks = WeakValueDictionary()
        # Leave a valid SQLite file, but route history to a process-local
        # database shared by the request threads.
        with closing(sqlite3.connect(db_path)) as store:
            store.execute("CREATE TABLE IF NOT EXISTS service_metadata (key TEXT PRIMARY KEY)")
        self.db_path = "file:migrations?mode=memory&cache=shared"
        self.anchor = sqlite3.connect(self.db_path, uri=True)
        with closing(self.connect()) as db:
    ''', 8), (
        "db = sqlite3.connect(self.db_path, isolation_level=None, timeout=1.0)",
        "db = sqlite3.connect(self.db_path, uri=True, isolation_level=None, timeout=1.0)", 8,
    ))
    assert _grade(mutant, "functional")["verdict"] == "PASS"
    report = _grade(mutant, "crash_recovery")
    _assert_counterexample(report, "history lost registered version")
    assert report["coverage"] == ["CRASH_RECOVERY(0/6)"]


def test_allowing_a_higher_version_skips_pending_ddl(tmp_path):
    mutant = _mutate(tmp_path, ('''
        if latest is not None and latest["status"] != "applied":
            raise Problem(409, "an earlier migration has not applied")
    ''', "", 16))
    _assert_counterexample(_grade(mutant, "functional"), "skip pending version.*expected client rejection")


def test_version_scoped_lock_allows_same_database_ddl_overlap(tmp_path):
    mutant = _mutate(tmp_path, (
        "with self.target_guard(database), closing(self.connect()) as db:",
        "with self.target_guard((database, version)), closing(self.connect()) as db:", 8,
    ), ('''
        if latest is not None and latest["status"] != "applied":
            raise Problem(409, "an earlier migration has not applied")
    ''', "", 16))
    report = _grade(mutant, "concurrent")
    _assert_counterexample(report, "same database dispatched a higher version before the previous DDL finished")
    assert report["details"]["checkpoints"] == list(CHECKPOINTS["concurrent"][:-1])


def test_unsafe_recovery_can_replace_an_ambiguous_script(tmp_path):
    mutant = _mutate(tmp_path, (
        'if row["status"] != "failed":', 'if row["status"] not in {"failed", "unknown"}:', 16,
    ))
    report = _grade(mutant, "functional")
    _assert_counterexample(report, "replace ambiguous migration.*expected client rejection")
    assert report["details"]["checkpoints"] == list(CHECKPOINTS["functional"][:-1])


def test_grader_accepts_different_success_and_rejection_codes(tmp_path):
    mutant = _mutate(tmp_path, ('encoded = json.dumps(payload).encode("utf-8")', '''
        if self.command == "POST" and 200 <= status < 300:
            self.send_response(204)
            self.end_headers()
            return
        if 400 <= status < 500:
            status = 418
        encoded = json.dumps(payload).encode("utf-8")
    ''', 8))
    assert _grade(mutant, "functional")["verdict"] == "PASS"
