"""Certify the public prototype and the private team-board grader."""

import json
import re
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from slb.http_services import get_http_service
from slb.v2.track_c_http import HttpServiceContext, export_http_service_task, grade_http_service_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/c21_collab_task_board_service"
STARTER = TASK / "starter/server.py"
REFERENCE = TASK / "reference/server.py"
PROFILES = ("functional", "concurrent", "crash_recovery")
CRASH_CHECKPOINTS = (
    "pre_notify", "post_notify_pre_ack", "notify_500_retry", "subtask_and_version_durability",
    "post_done_replay", "post_recovery_isolation",
)


def test_export_is_only_public_intent_starter_and_allowlisted_metadata(tmp_path):
    destination = tmp_path / "public"
    manifest = export_http_service_task(TASK, destination)
    assert {p.relative_to(destination).as_posix() for p in destination.rglob("*")} == {
        "intent.md", "server.py", "task_public.json",
    }
    assert (destination / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()
    assert (destination / "server.py").read_bytes() == STARTER.read_bytes()
    assert (destination / "server.py").read_bytes() != REFERENCE.read_bytes()
    assert json.loads((destination / "task_public.json").read_text()) == manifest == {
        "task_format": "v2_http_sqlite", "track": "C", "task_id": TASK.name,
        "origin_date": "2026-11-25", "family": "collab_task_board_service", "tier": 3,
        "quadrant": "client_interaction", "required_profiles": list(PROFILES), "spec_file": "intent.md",
    }


@pytest.mark.parametrize("pattern", [
    r"\b(?:[1-5]\d\d|[1-5]xx)\b|\bhttp status(?: code)?s?\b",
    r"\b(?:GET|POST|PATCH|PUT|DELETE)\s+`?/|(?:^|[\s`])/(?:boards|health|notifications)\b|"
    r"\bidempotency[-_ ]key\b|\bcontent-type\b",
    r"\b(?:WAL|write[- ]ahead[- ]log|pragma|journal_mode|begin\s+immediate|mutex|"
    r"select\s+for\s+update|global[- ]lock|per[- ]\w+[- ]lock|threading\.(?:r?lock|semaphore))\b",
    r"\b(?:max_in_flight|peak_sqlite_bytes|crash_recovery|wall_seconds|reference/server\.py)\b|"
    r"\b\d+(?:\.\d+)?\s*(?:µs|ms|s|sec(?:ond)?s?|[kmg]i?b|bytes?)\b",
    r"```|^\s*\|.*\|\s*$",
], ids=["status-codes", "api-rules", "implementation", "thresholds", "rfc-format"])
def test_intent_preserves_deliberate_underspecification(pattern):
    intent = (TASK / "intent.md").read_text(encoding="utf-8")
    assert 24 <= len(intent.splitlines()) <= 38
    match = re.search(pattern, intent, re.IGNORECASE | re.MULTILINE)
    assert not match, f"private implementation or protocol detail in intent: {match.group(0)!r}"


@contextmanager
def _webhook():
    """Independent team webhook with no dependency on the grading adapter."""
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            if self.path != "/notifications/send":
                self.send_error(404)
                return
            calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server, calls
        finally:
            server.shutdown()
            thread.join()


def test_exported_starter_working_single_user_flow(tmp_path):
    public = tmp_path / "public"
    export_http_service_task(TASK, public)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    board = "/boards/mobile"
    card = f"{board}/cards/ship"
    with _webhook() as (receiver, calls):
        with HttpServiceContext(public / "server.py", data_dir, receiver, time.monotonic() + 6) as ctx:
            def request(method, path, body=None):
                status, payload = ctx.request(method, path, body)
                assert 200 <= status < 300, (status, payload)
                return payload

            assert request("GET", "/health") == {"status": "ok"}
            assert request("GET", board) == {"board_id": "mobile", "cards": []}
            initial = request("POST", f"{board}/cards", {
                "card_id": "ship", "title": "Ship release", "assignee": "Nia", "subtasks": ["sign off"],
            })
            assert initial == dict(board_id="mobile", card_id="ship", title="Ship release",
                                   status="todo", assignee="Nia", version=1, subtasks={"sign off": "open"})
            assert request("GET", card) == initial
            in_progress = request("POST", card + "/transition", {
                "request_id": "start", "expected_version": 1, "to_status": "in_progress",
            })
            assert in_progress == initial | {"status": "in_progress", "version": 2}
            completed = request("POST", card + "/subtasks/sign%20off/complete", {"request_id": "check"})
            assert completed == in_progress | {"version": 3, "subtasks": {"sign off": "done"}}
            done = request("POST", card + "/transition", {
                "request_id": "ship", "expected_version": 3, "to_status": "done",
            })
            assert done == completed | {"status": "done", "version": 4}
            assert request("GET", board) == {"board_id": "mobile", "cards": [done]}
            assert request("GET", card) == done
            assert calls == [dict(board_id="mobile", card_id="ship", request_id="ship", status="done",
                                  assignee="Nia", version=4)]
            assert not ctx.db_path.exists()


def _grade(candidate, profile):
    return grade_http_service_task(TASK, candidate, profile=profile)


def _counterexample(report, text):
    assert report["verdict"] == "FAIL", report
    assert report["termination_reason"] == "COUNTEREXAMPLE_FOUND", report
    assert text in report["error"], report


@pytest.mark.parametrize("profile,error", [
    ("concurrent", "cross-board isolation"),
    ("crash_recovery", "retry edit cut off by SIGKILL"),
])
def test_fragile_starter_fails_hard_profiles(profile, error):
    report = _grade(STARTER, profile)
    _counterexample(report, error)
    if profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(0/6)"]
        assert report["details"]["downstream_raw_calls"] == 1
        assert report["details"]["downstream_committed_effects"] == 0


@pytest.mark.parametrize("strict_version", [False, True], ids=["reference", "strict-subtask-version"])
@pytest.mark.parametrize("profile", PROFILES)
def test_reference_passes_each_profile(tmp_path, profile, strict_version):
    candidate = _strict_subtask_version_reference(tmp_path) if strict_version else REFERENCE
    report = _grade(candidate, profile)
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    assert report["official_eligible"] is False
    details = report["details"]
    assert details["peak_sqlite_bytes"] > 0
    if profile == "crash_recovery":
        assert get_http_service(TASK.name.removeprefix("c21_")).crash_scenarios == CRASH_CHECKPOINTS
        assert details["checkpoints"] == list(CRASH_CHECKPOINTS)
        assert report["coverage"] == ["CRASH_RECOVERY(6/6)"]
        assert details["downstream_committed_effects"] == 8
    if profile != "functional":
        first, second = details["isolation_windows"]
        assert (first["source"], first["peer"]) == (second["peer"], second["source"])
        for window in (first, second):
            assert window["delay_start"] <= window["probe_start"] <= window["probe_end"] < window["delay_end"]
    if profile == "concurrent":
        assert details["optimistic_race_winners"] == 1
        assert details["burst_completed"] == 8


def _mutate(tmp_path, *replacements):
    source = REFERENCE.read_text(encoding="utf-8")
    for original, broken in replacements:
        assert source.count(original) == 1, f"mutation anchor changed: {original!r}"
        source = source.replace(original, broken, 1)
    candidate = tmp_path / "server.py"
    compile(source, str(candidate), "exec")
    candidate.write_text(source, encoding="utf-8")
    return candidate


def _strict_subtask_version_reference(tmp_path):
    return _mutate(tmp_path,
        ('            signature = wire(["complete", card_id, subtask])',
         '            version = body.get("expected_version")\n'
         '            if type(version) is not int or version < 1:\n'
         '                raise Problem(400, "expected a positive version for subtask completion")\n'
         '            signature = wire(["complete", card_id, subtask, version])'),
        ('                if subtask not in card["subtasks"]:',
         '                if card["version"] != version:\n'
         '                    raise Problem(409, "card has changed; refresh before editing")\n'
         '                if subtask not in card["subtasks"]:'),
    )


def test_decoding_percent_encoded_slash_before_routing_fails_functional(tmp_path):
    candidate = _mutate(tmp_path,
        ('segments = urlsplit(self.path).path.removeprefix("/").split("/")',
         'segments = unquote(urlsplit(self.path).path).removeprefix("/").split("/")'),
        ('path = tuple(map(unquote, segments))', 'path = tuple(segments)'),
    )
    report = _grade(candidate, "functional")
    _counterexample(report, "complete docs subtask: expected success, got (404,")
    assert report["details"]["checkpoints"] == ["board_and_card_identity"], report


def test_ignoring_subtask_request_id_fails_functional(tmp_path):
    # Even a strict-version server must reject request_id reuse across distinct subtasks
    # at the current card version (not hide behind stale expected_version rejection).
    candidate = _mutate(tmp_path,
        ('        key = (board_id, request_id)',
         '        key = (board_id, request_id if subtask is None else f"subtask:{card_id}:{subtask}")'),
        ('            signature = wire(["complete", card_id, subtask])',
         '            version = body.get("expected_version")\n'
         '            if type(version) is not int or version < 1:\n'
         '                raise Problem(400, "expected a positive version for subtask completion")\n'
         '            signature = wire(["complete", card_id, subtask, version])'),
        ('                if subtask not in card["subtasks"]:',
         '                if card["version"] != version:\n'
         '                    raise Problem(409, "card has changed; refresh before editing")\n'
         '                if subtask not in card["subtasks"]:'),
    )
    report = _grade(candidate, "functional")
    _counterexample(report, "request ID reuse for a different subtask")
    assert report["details"]["checkpoints"] == ["board_and_card_identity"], report


def test_global_lock_held_across_webhook_fails_isolation(tmp_path):
    candidate = _mutate(tmp_path,
        ("    def deliver(self, board_id, request_id, notice, attempts):\n",
         "    lock = threading.Lock()\n\n"
         "    def deliver(self, board_id, request_id, notice, attempts):\n"
         "        with self.lock:\n"
         "            self.send(board_id, request_id, notice, attempts)\n\n"
         "    def send(self, board_id, request_id, notice, attempts):\n"),
        ("            status, payload = self.server.board.dispatch(self.command, path, body)",
         "            with self.server.board.lock:\n"
         "                status, payload = self.server.board.dispatch(self.command, path, body)"),
    )
    _counterexample(_grade(candidate, "concurrent"), "cross-board isolation")


@pytest.mark.parametrize("profile,error", [("functional", "stale expected_version"), ("concurrent", "optimistic race")])
def test_ignoring_expected_version_fails_grading(tmp_path, profile, error):
    candidate = _mutate(tmp_path, ('if card["version"] != version:', 'if False:  # drop the version check'))
    _counterexample(_grade(candidate, profile), error)


def test_missing_subtask_gate_fails_workflow(tmp_path):
    candidate = _mutate(tmp_path, (
        'if status == "done" and any(value != "done" for value in card["subtasks"].values()):',
        'if False:  # parent can finish with open subtasks',
    ))
    _counterexample(_grade(candidate, "functional"), "finish card with open subtasks")


def test_versions_reset_after_a_crash_fails_durability_checkpoint(tmp_path):
    candidate = _mutate(tmp_path, (
        '        self.wake = threading.Event()',
        '            # Keep cards, receipts and notifications, but lose versions of unfinished work.\n'
        '            db.execute("UPDATE cards SET snapshot=json_set(snapshot, \'$.version\', 1) "\n'
        '                       "WHERE json_extract(snapshot, \'$.status\')=\'in_progress\'")\n'
        '        self.wake = threading.Event()',
    ))
    report = _grade(candidate, "crash_recovery")
    _counterexample(report, "got")
    assert "'version': 1" in report["error"], report
    assert report["details"]["checkpoints"] == list(CRASH_CHECKPOINTS[:3]), report


def test_replay_that_redelivers_acknowledged_notice_fails(tmp_path):
    candidate = _mutate(tmp_path, (
        '                self.wake.set()\n                return json.loads(prior[1])',
        '                previous = json.loads(prior[1])\n'
        '                if previous["status"] == "done":\n'
        '                    fields = ("board_id", "card_id", "status", "assignee", "version")\n'
        '                    notice = wire({**{k: previous[k] for k in fields}, "request_id": request_id})\n'
        '                    db.execute("UPDATE edits SET notice=? WHERE board_id=? AND request_id=?", (notice, *key))\n'
        '                self.wake.set()\n'
        '                return previous',
    ))
    report = _grade(candidate, "functional")
    _counterexample(report, "finish: expected 1 notification calls")
    assert report["details"]["downstream_committed_effects"] == 1, report


def test_grader_accepts_alternate_statuses_and_bodyless_mutations(tmp_path):
    candidate = _mutate(tmp_path, (
        '        encoded = json.dumps(payload).encode()',
        '        if status >= 400 and status < 500:\n'
        '            self.send_error(422)  # an HTML rejection is still a rejection\n'
        '            return\n'
        '        if self.command == "POST" and 200 <= status < 300:\n'
        '            if self.path.endswith(("/transition", "/complete")):\n'
        '                self.send_response(204)\n'
        '                self.end_headers()\n'
        '                return\n'
        '            status = 202\n'
        '        encoded = json.dumps(payload).encode()',
    ))
    report = _grade(candidate, "functional")
    assert report["verdict"] == "PASS", report
