"""Certify the exported upload prototype and the production HTTP profiles."""

import base64
import hashlib
import json
import re
import sqlite3
import textwrap
import threading
import time
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from slb.scoring import _validate_report
from slb.v2.track_c_http import HttpServiceContext, export_http_service_task, grade_http_service_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/c21_resumable_upload_registry_service"
STARTER = TASK / "starter/server.py"
REFERENCE = TASK / "reference/server.py"
PROFILES = ("functional", "concurrent", "crash_recovery")
CHECKPOINTS = {
    "functional": (
        "offset_integrity", "checksum_and_completion", "abort_and_replay", "gateway_retry_and_ambiguity",
    ),
    "concurrent": (
        "mirrored_publish_isolation", "conflicting_chunk_race", "concurrent_finalize_replay", "abort_vs_finalize",
    ),
    "crash_recovery": (
        "partial_upload", "aborted_tombstone", "before_object_commit", "after_object_commit_before_reply",
        "ambiguous_publish_restart", "confirmed_publish_restart",
    ),
}


@pytest.fixture
def public_bundle(tmp_path):
    destination = tmp_path / "public"
    return destination, export_http_service_task(TASK, destination)


def test_exact_public_export(public_bundle):
    destination, manifest = public_bundle
    public_sources = {"intent.md": TASK / "intent.md", "server.py": STARTER}
    assert {entry.relative_to(destination).as_posix() for entry in destination.rglob("*")} == {
        *public_sources, "task_public.json",
    }
    for name, source in public_sources.items():
        assert (destination / name).read_bytes() == source.read_bytes(), name
    for name in (*public_sources, "task_public.json"):
        assert (destination / name).is_file() and not (destination / name).is_symlink(), name
    public = json.loads((destination / "task_public.json").read_text(encoding="utf-8"))
    assert public == manifest == {
        "task_format": "v2_http_sqlite",
        "track": "C",
        "task_id": TASK.name,
        "origin_date": "2026-11-26",
        "family": "resumable_upload_registry_service",
        "tier": 3,
        "quadrant": "system_tools_lang",
        "required_profiles": list(PROFILES),
        "spec_file": "intent.md",
    }


def test_intent_is_short():
    line_count = len((TASK / "intent.md").read_text(encoding="utf-8").splitlines())
    assert 28 <= line_count <= 36, f"public intent has {line_count} lines"


@pytest.mark.parametrize("pattern", [
    r"(?<!SHA-)\b(?:[1-5][0-9]{2}|[1-5]xx|http status(?: code)?s?)\b",
    r"\b(?:GET|POST|PATCH|PUT|DELETE)\s+`?/|(?:^|[\s`])/(?:uploads|objects|health)\b|"
    r"\b(?:upload_id|object_id|x-artifact-sha256|application/octet-stream|idempotency[-_]key)\b",
    r"\b(?:WAL|write[- ]ahead[- ]log|journal_mode|pragma|mutex|begin\s+immediate|"
    r"select\s+for\s+update|busy_timeout|global[- ]lock|per[- ]\w+[- ]lock|threading\.\w+)\b",
    r"\b(?:max_in_flight|max_wall_seconds|crash_recovery|peak_sqlite_bytes|reference/server\.py|"
    r"resumable_upload_registry_service)\b|"
    r"\b\d+(?:\.\d+)?[- ]*(?:µs|ms|s|secs?|seconds?|millis(?:econds?)?|[km]i?b|bytes?)\b",
    r"```|~~~|^\s*\|.*\|\s*$",
], ids=["status-codes", "wire-recipes", "locking-recipes", "thresholds", "rfc-format"])
def test_intent_does_not_prescribe_implementation(pattern):
    intent = (TASK / "intent.md").read_text(encoding="utf-8")
    match = re.search(pattern, intent, flags=re.IGNORECASE | re.MULTILINE)
    assert match is None, match.group() if match else None


@contextmanager
def _binary_gateway():
    """Tiny independent HTTP receiver, not the production grader's gateway."""
    calls = []

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_PUT(self):
            length = self.headers.get("Content-Length")
            if not length or not length.isdecimal() or int(length) > 4096:
                self.send_error(400)
                return
            self.connection.settimeout(2)
            body = self.rfile.read(int(length))
            calls.append((self.path, length, self.headers.get("Content-Type"),
                          self.headers.get("X-Artifact-SHA256"), body))
            receipt = json.dumps({"object_id": "artifact-receipt-7"}).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(receipt)))
            self.end_headers()
            self.wfile.write(receipt)

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}"), calls
        finally:
            server.shutdown()
            worker.join()


def _patch(offset, data):
    return {"offset": offset, "chunk": base64.b64encode(data).decode("ascii")}


def test_exported_starter_resumes_and_publishes_binary_data(public_bundle, tmp_path):
    public, _ = public_bundle
    chunks = (b"\x00\xf9\xff\x01", b"artifact\r\n\x80\x00")
    content = b"".join(chunks)
    digest = hashlib.sha256(content).hexdigest()
    workdir = tmp_path / "data"
    workdir.mkdir()

    with _binary_gateway() as (gateway, calls):
        with HttpServiceContext(public / "server.py", workdir, gateway, time.monotonic() + 5) as ctx:
            def request(method, path, body=None):
                status, snapshot = ctx.request(method, path, body)
                assert 200 <= status < 300, (method, path, status, snapshot)
                return snapshot

            assert request("GET", "/health") == {"status": "ok"}
            opened = request("POST", "/uploads", {"size": len(content), "sha256": digest.upper()})
            upload_id = opened["upload_id"]
            assert isinstance(upload_id, str) and upload_id
            quoted = quote(upload_id, safe="")
            path = f"/uploads/{quoted}"
            assert opened == {
                "upload_id": upload_id, "size": len(content), "sha256": digest, "offset": 0, "status": "open",
            }
            offset = 0
            for chunk in chunks:
                data = _patch(offset, chunk)
                offset += len(chunk)
                snapshot = {**opened, "offset": offset}
                assert request("PATCH", path, data) == snapshot
                assert request("GET", path) == snapshot
            assert calls == []
            published = request("POST", f"{path}/finalize")
            assert published == {
                **opened, "offset": len(content), "status": "published", "object_id": "artifact-receipt-7",
            }
            assert request("GET", path) == published
        assert calls == [(f"/objects/{quoted}", str(len(content)), "application/octet-stream", digest, content)]


def _grade(candidate, profile):
    report = grade_http_service_task(TASK, candidate, profile=profile)
    assert report["task_id"] == TASK.name and report["track"] == "C", report
    assert report["http_profile"] == profile and report["official_eligible"] is False, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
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
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "PASS", "COMPLETED", 1,
    ), report
    details = report["details"]
    assert tuple(details["checkpoints"]) == CHECKPOINTS[profile], report
    assert details["peak_sqlite_bytes"] > 0, report
    assert 0 < details["downstream_committed_effects"] <= details["downstream_raw_calls"], report
    if profile == "functional":
        assert report["coverage"] == ["SAMPLED(4)"], report
    if profile == "concurrent":
        (coverage,) = report["coverage"]
        assert re.fullmatch(r"CONCURRENT_SAMPLED\(4,max_in_flight=[1-9]\d*\)", coverage), report
        windows = details["isolation"]
        assert set(windows) == {"left_slow_right_fast", "right_slow_left_fast"}, report
        for window in windows.values():
            assert (0 <= window["read_seconds"] <= window["read_and_write_seconds"]
                    <= window["read_write_and_publish_seconds"] <= window["delay_seconds"]), report
    if profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(6/6)"], report


@pytest.mark.parametrize(("profile", "diagnostic"), [
    ("functional", r"out.of.order chunk gap.*expected client rejection"),
    ("concurrent", r"cross.upload isolation"),
    ("crash_recovery", r"read upload.*404"),
], ids=PROFILES)
def test_exported_starter_fails_beyond_the_happy_path(public_bundle, profile, diagnostic):
    destination, _ = public_bundle
    report = _grade(destination / "server.py", profile)
    _assert_counterexample(report, diagnostic)
    assert report["details"]["checkpoints"] == [], report
    if profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(0/6)"], report


def _mutate(tmp_path, *edits):
    """Use exact anchor blocks in syntax-checked copies, never alter reference or grader."""
    def block(text, indent):
        return textwrap.indent(textwrap.dedent(text).strip("\n"), " " * indent)

    source = "\n" + REFERENCE.read_text(encoding="utf-8")
    for before, after, indent in edits:
        before = "\n" + block(before, indent) + "\n"
        assert source.count(before) == 1, f"reference mutation anchor changed: {before!r}"
        source = source.replace(before, "\n" + block(after, indent) + "\n", 1)
    candidate = tmp_path / "server.py"
    source = source[1:]
    compile(source, str(candidate), "exec")
    candidate.write_text(source, encoding="utf-8")
    return candidate



def test_retry_accepting_a_prefix_is_rejected(tmp_path):
    # A client retry may match the bytes but not the accepted request boundary.
    mutant = _mutate(tmp_path, (
        'if offset < row["offset"] and self.chunk_at(db, upload_id, offset) == chunk:',
        'if offset < row["offset"] and (self.chunk_at(db, upload_id, offset) or b"").startswith(chunk):',
        8,
    ))
    report = _grade(mutant, "functional")
    _assert_counterexample(report, r"prefix|partial|boundary|overlap|retry")
    assert report["details"]["checkpoints"] == [], report


def test_size_only_finalize_is_rejected(tmp_path):
    # Complete length is not enough to trust the staged artifact.
    mutant = _mutate(tmp_path, (
        'if digest.hexdigest() != row["sha256"]:',
        'if False:  # Do not verify the artifact hash.',
        8,
    ))
    report = _grade(mutant, "functional")
    _assert_counterexample(report, r"checksum|digest|sha-?256|corrupt|mismatch")
    assert report["details"]["checkpoints"] == ["offset_integrity"], report


def test_global_gateway_lock_fails_mirrored_isolation(tmp_path):
    mutant = _mutate(tmp_path, ("def publish(self, row, chunks):", """
        outbound_lock = threading.Lock()

        def publish(self, row, chunks):
            with self.outbound_lock:
                return self.serialized_publish(row, chunks)

        def serialized_publish(self, row, chunks):
    """, 4))
    report = _grade(mutant, "concurrent")
    _assert_counterexample(report, r"isolation|unrelated")
    assert report["details"]["checkpoints"] == [], report


def test_later_unavailable_reply_cannot_erase_an_earlier_ambiguous_publish(tmp_path):
    # A definitive failure of a retry doesn't say what happened on the first PUT.
    mutant = _mutate(tmp_path, ("if code == 503 and not was_publishing:", "if code == 503:", 12))
    report = _grade(mutant, "functional")
    _assert_counterexample(report, r"abort.*committed ambiguous publish")
    assert report["details"]["checkpoints"] == list(CHECKPOINTS["functional"][:-1]), report


def test_discarding_aborted_tombstones_on_startup_fails_recovery(tmp_path):
    # Deleting staged bytes is correct; a cleanup job deleting the tombstone is not.
    anchor = 'with closing(self.connect()) as db:\n    if db.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":'
    mutant = _mutate(tmp_path, (anchor, """
        with closing(self.connect()) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'uploads'").fetchone():
                db.execute("DELETE FROM uploads WHERE status = 'aborted'")
            if db.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
    """, 8))
    report = _grade(mutant, "crash_recovery")
    _assert_counterexample(report, r"abort|tombstone|read upload.*404")
    assert report["details"]["checkpoints"] == ["partial_upload"], report
    assert report["coverage"] == ["CRASH_RECOVERY(1/6)"], report


def test_retry_using_a_new_gateway_identity_fails_after_restart(tmp_path):
    # The visible upload ID stays the same, but the resource identity used for
    # a resumed PUT is mistakenly regenerated after an ambiguous outcome.
    mutant = _mutate(tmp_path, (
        "receipt = self.gateway.publish(row, self.iter_chunks(db, row))",
        """
        publish_row = {**row, "upload_id": uuid4().hex} if was_publishing else row
        receipt = self.gateway.publish(publish_row, self.iter_chunks(db, row))
        """, 12,
    ))
    report = _grade(mutant, "crash_recovery")
    _assert_counterexample(report, r"committed object at the gateway|resource identity")
    assert report["details"]["checkpoints"] == ["partial_upload", "aborted_tombstone"], report
    assert report["coverage"] == ["CRASH_RECOVERY(2/6)"], report


def test_grader_allows_different_success_and_client_error_codes(tmp_path):
    # Preserve the required snapshots and status classes, not reference codes.
    mutant = _mutate(tmp_path, ("self.send_response(status)", """
        if self.path != "/health" and 200 <= status < 300:
            status = 202
        elif 400 <= status < 500:
            status = 418
        self.send_response(status)
    """, 12))
    report = _grade(mutant, "functional")
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "PASS", "COMPLETED", 1,
    ), report



def test_blind_append_ignoring_client_offsets_fails(tmp_path):
    # Model the prototype mistake while keeping all other reference safeguards.
    offset_check = 'if offset < row["offset"] and self.chunk_at(db, upload_id, offset) == chunk:'
    mutant = _mutate(tmp_path, (offset_check, f'offset = row["offset"]\n{offset_check}', 8))
    report = _grade(mutant, "functional")
    _assert_counterexample(report, r"out.of.order chunk gap.*expected client rejection")
    assert report["details"]["checkpoints"] == [], report


def test_durable_offsets_with_volatile_chunks_fail_after_restart(tmp_path):
    # Metadata stays in SQLite, but the bytes and the exact retry history live
    # only in process memory. It behaves normally until the process is killed.
    mutant = _mutate(tmp_path, (
        "self.db_path = db_path",
        "self.db_path = db_path\nself.volatile_chunks = {}", 8,
    ), (
        '''
        @staticmethod
        def chunk_at(db, upload_id, offset):
            with closing(db.execute("SELECT data FROM chunks WHERE upload_id = ? AND offset = ?",
                                    (upload_id, offset))) as cursor:
                row = cursor.fetchone()
                return row["data"] if row is not None else None
        ''',
        '''
        def chunk_at(self, db, upload_id, offset):
            return self.volatile_chunks.get((upload_id, offset))
        ''', 4,
    ), (
        'db.execute("INSERT INTO chunks (upload_id, offset, data) VALUES (?, ?, ?)",\n'
        '           (upload_id, offset, chunk))',
        'self.volatile_chunks[upload_id, offset] = chunk', 12,
    ))
    live = _grade(mutant, "functional")
    assert live["verdict"] == "PASS", live
    recovered = _grade(mutant, "crash_recovery")
    _assert_counterexample(recovered, r"replay last durable chunk after crash|durable.*chunk")
    assert recovered["details"]["checkpoints"] == [], recovered
    assert recovered["coverage"] == ["CRASH_RECOVERY(0/6)"], recovered


def test_reference_purges_only_settled_staged_bytes(tmp_path):
    # Reference implementation regression, not a schema requirement on submissions.
    content = b"\x00\xffstaged"
    with _binary_gateway() as (gateway, calls):
        with HttpServiceContext(REFERENCE, tmp_path, gateway, time.monotonic() + 5) as ctx:
            def stage():
                status, row = ctx.request("POST", "/uploads", {
                    "size": len(content), "sha256": hashlib.sha256(content).hexdigest(),
                })
                assert 200 <= status < 300, (status, row)
                path = "/uploads/" + quote(row["upload_id"], safe="")
                status, full = ctx.request("PATCH", path, _patch(0, content))
                assert 200 <= status < 300 and full["offset"] == len(content), (status, full)
                return row["upload_id"], path

            def staged_rows():
                with closing(sqlite3.connect(ctx.db_path.as_uri() + "?mode=ro", uri=True)) as db:
                    return set(db.execute("SELECT upload_id, offset, data FROM chunks"))

            publish_id, publish_path = stage()
            abort_id, abort_path = stage()
            sibling_id, _ = stage()
            assert staged_rows() == {(key, 0, content) for key in (publish_id, abort_id, sibling_id)}

            status, aborted = ctx.request("DELETE", abort_path)
            assert 200 <= status < 300 and aborted["status"] == "aborted", (status, aborted)
            assert aborted["offset"] == len(content) and "object_id" not in aborted
            assert staged_rows() == {(key, 0, content) for key in (publish_id, sibling_id)}
            assert calls == []

            status, published = ctx.request("POST", f"{publish_path}/finalize", {})
            assert 200 <= status < 300 and published["status"] == "published", (status, published)
            assert published["offset"] == len(content) and published["object_id"] == "artifact-receipt-7"
            assert staged_rows() == {(sibling_id, 0, content)}
            assert calls == [(
                "/objects/" + quote(publish_id, safe=""), str(len(content)),
                "application/octet-stream", hashlib.sha256(content).hexdigest(), content,
            )]
