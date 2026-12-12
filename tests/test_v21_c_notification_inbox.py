"""Exercise the public prototype and certify the private notification inbox grader."""

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from slb.scoring import _validate_report
from slb.v2.track_c_http import HttpServiceContext, export_http_service_task, grade_http_service_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/c21_notification_inbox_service"
STARTER = TASK / "starter/server.py"
REFERENCE = TASK / "reference/server.py"
CHECKPOINTS = {
    "functional": (
        "ingestion_and_replay", "mute_policy", "read_watermarks", "transient_and_ambiguous_push",
    ),
    "concurrent": (
        "mirrored_cross_user_isolation", "concurrent_duplicate_storm",
        "concurrent_device_watermarks", "concurrent_mute_and_delivery",
    ),
    "crash_recovery": (
        "pre_push_commit", "post_push_pre_ack", "retry_after_transient", "read_progress_survives",
        "mute_preferences_survive", "post_recovery_isolation",
    ),
}


def test_export_contains_only_public_assets(tmp_path):
    public = tmp_path / "public"
    manifest = export_http_service_task(TASK, public)
    sources = {"intent.md": TASK / "intent.md", "server.py": STARTER}
    assert {p.relative_to(public).as_posix() for p in public.rglob("*")} == {
        "task_public.json", *sources,
    }
    for name, original in sources.items():
        assert (public / name).read_bytes() == original.read_bytes(), name
    assert json.loads((public / "task_public.json").read_text(encoding="utf-8")) == manifest
    assert set(manifest) == {
        "task_format", "track", "task_id", "origin_date", "family", "tier", "quadrant",
        "required_profiles", "spec_file",
    }
    assert manifest["track"] == "C" and manifest["task_format"] == "v2_http_sqlite"
    assert manifest["task_id"] == TASK.name and manifest["spec_file"] == "intent.md"
    assert manifest["required_profiles"] == list(CHECKPOINTS)


def test_intent_is_short():
    intent = (TASK / "intent.md").read_text(encoding="utf-8")
    assert 28 <= len(intent.splitlines()) <= 36


@pytest.mark.parametrize("pattern", [
    r"\b(?:[1-5][0-9]{2}|[1-5]xx|http status(?: code)?s?)\b",
    r"\b(?:GET|POST|PATCH|PUT|DELETE)\s+`?/|"
    r"(?:^|[\s`])/(?:health|users|push/send)\b|"
    r"\b(?:notification_id|idempotency[-_]key|read_through|push_status)\b",
    r"\b(?:WAL|write[- ]ahead[- ]log|journal_mode|pragma|mutex|begin\s+immediate|"
    r"select\s+for\s+update|global[- ]lock|per[- ]\w+[- ]lock)\b",
    r"\b(?:max_in_flight|crash_recovery|max_wall_seconds|peak_sqlite_bytes|reference/server\.py)\b|"
    r"\b\d+(?:\.\d+)?[- ]*(?:µs|ms|s|secs?|seconds?|milliseconds?|[km]i?b|bytes?)\b",
    r"```|^\s*\|.*\|\s*$",
], ids=["status-dictation", "routes-and-fields", "implementation-recipe", "private-budgets", "rfc-format"])
def test_intent_does_not_dictate_implementation_or_reveal_grader(pattern):
    intent = (TASK / "intent.md").read_text(encoding="utf-8")
    match = re.search(pattern, intent, re.IGNORECASE | re.MULTILINE)
    assert not match, match.group(0) if match else None


@pytest.fixture
def push_gateway():
    """An independent loopback service: no grading plugin or proxy ledger."""
    calls = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/push/send":
                self.send_error(404)
                return
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            key = data.pop("idempotency_key", None) or self.headers.get("Idempotency-Key")
            if not isinstance(key, str) or not key.strip():
                self.send_error(400, "missing delivery key")
                return
            calls.append((data, key))
            payload = json.dumps({"push_id": "mobile-receipt-01"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        server.url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server, calls
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def running_starter(tmp_path, monkeypatch, push_gateway):
    public = tmp_path / "public"
    export_http_service_task(TASK, public)
    workdir = tmp_path / "data"
    workdir.mkdir()
    server, calls = push_gateway
    # A healthy gateway lives at the CLI URL; the environment URL has no such route.
    monkeypatch.setenv("SLB_DOWNSTREAM_URL", server.url + "/wrong-base")
    with HttpServiceContext(public / "server.py", workdir, server, time.monotonic() + 8) as ctx:
        def request(method, url, body=None):
            status, observed = ctx.request(method, url, body)
            assert 200 <= status < 300, (method, url, status, observed)
            return observed

        yield request, calls


def test_exported_starter_reads_notifications_without_consuming_them(running_starter):
    request, calls = running_starter
    user = "mira"
    inbox = f"/users/{user}/inbox"
    assert request("GET", "/health") == {"status": "ok"}
    assert request("GET", inbox) == {"user_id": user, "cursor": 0, "read_through": 0, "notifications": []}

    briefing = {"notification_id": "morning-briefing", "channel": "news", "priority": "normal",
                "message": "Today's project digest is ready."}
    mention = {"notification_id": "review-mention", "channel": "mentions", "priority": "high",
               "message": "Mira, please review the release notes."}
    request("POST", inbox, briefing)
    request("POST", inbox, mention)
    view = request("GET", inbox)
    assert view["user_id"] == user and view["read_through"] == 0
    newest, oldest = view["notifications"]
    assert 0 < oldest["seq"] < newest["seq"] == view["cursor"]
    assert oldest == {**briefing, "seq": oldest["seq"], "read": False, "push_status": "suppressed"}
    assert newest == {**mention, "seq": newest["seq"], "read": False, "push_status": "sent"}
    assert request("GET", inbox) == view

    request("POST", f"{inbox}/{mention['notification_id']}/read", {})
    assert request("GET", inbox) == {**view, "notifications": [{**newest, "read": True}, oldest]}
    request("POST", f"{inbox}/read-all", {"through": view["cursor"]})
    assert request("GET", inbox) == {
        **view, "read_through": view["cursor"], "notifications": [{**row, "read": True} for row in (newest, oldest)],
    }
    (sent, key), = calls
    assert sent == {**mention, "user_id": user}
    assert key


def test_exported_starter_accepts_while_muted_and_resumes_for_new_items(running_starter):
    request, calls = running_starter
    base = "/users/mira"
    mutes = f"{base}/mutes"
    inbox = f"{base}/inbox"
    assert request("GET", mutes) == {"user_id": "mira", "muted_channels": []}
    request("POST", f"{mutes}/invites", {"muted": True})
    assert request("GET", mutes) == {"user_id": "mira", "muted_channels": ["invites"]}
    quiet = {"notification_id": "design-invite", "channel": "invites", "priority": "high",
             "message": "The design review moved to Friday."}
    request("POST", inbox, quiet)
    stored, = request("GET", inbox)["notifications"]
    assert stored == {**quiet, "seq": stored["seq"], "read": False, "push_status": "suppressed"}
    assert calls == []

    request("POST", f"{mutes}/invites", {"muted": False})
    assert request("GET", mutes) == {"user_id": "mira", "muted_channels": []}
    assert request("GET", inbox)["notifications"] == [stored]
    live = {**quiet, "notification_id": "launch-invite", "message": "You are invited to the launch review."}
    request("POST", inbox, live)
    newest, oldest = request("GET", inbox)["notifications"]
    assert newest == {**live, "seq": newest["seq"], "read": False, "push_status": "sent"}
    assert oldest == stored and newest["seq"] > oldest["seq"]
    (sent, _key), = calls
    assert sent == {**live, "user_id": "mira"}


def _grade(candidate, profile):
    report = grade_http_service_task(TASK, candidate, profile=profile)
    assert report["task_id"] == TASK.name and report["http_profile"] == profile, report
    assert report["track"] == "C" and report["task_format"] == "v2_http_sqlite", report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert report["official_eligible"] is False, report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    _validate_report(report, 1)
    return report


def _passes(report):
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "PASS", "COMPLETED", 1,
    ), report
    profile = report["http_profile"]
    details = report["details"]
    assert tuple(details["checkpoints"]) == CHECKPOINTS[profile], report
    assert 0 < details["downstream_committed_effects"] <= details["downstream_raw_calls"], report
    assert details["peak_sqlite_bytes"] > 0, report
    if profile == "concurrent":
        assert set(details["isolation"]) == {"a_to_b", "b_to_a"}, report
    if profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(6/6)"], report
        assert set(details["isolation"]) == {"after_recovery"}, report
        assert details["downstream_raw_calls"] > details["downstream_committed_effects"], report
    for window in details.get("isolation", {}).values():
        assert (window["delay_start"] <= window["probe_start"] <= window["read_end"]
                <= window["writes_end"] <= window["probe_end"] < window["delay_end"]), window


def _fails(report, diagnostic, *, checkpoint):
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0,
    ), report
    assert re.search(diagnostic, report["error"], re.IGNORECASE), report
    order = CHECKPOINTS[report["http_profile"]]
    assert tuple(report["details"]["checkpoints"]) == order[:order.index(checkpoint)], report
    return report["details"]


@pytest.mark.parametrize("profile", CHECKPOINTS)
def test_reference_passes_all_profiles(profile):
    _passes(_grade(REFERENCE, profile))


@pytest.mark.parametrize(("profile", "diagnostic", "checkpoint"), [
    ("functional", r"settled notification replay re-dispatched", "ingestion_and_replay"),
    ("concurrent", r"cross-user isolation", "mirrored_cross_user_isolation"),
    ("crash_recovery", r"accepted notification.*not durable.*before replay", "pre_push_commit"),
])
def test_starter_fails_beyond_its_happy_path(profile, diagnostic, checkpoint):
    _fails(_grade(STARTER, profile), diagnostic, checkpoint=checkpoint)


def _mutate(tmp_path, anchor, replacement):
    """Keep the real server intact except for one checked, compiling source change."""
    source = REFERENCE.read_text(encoding="utf-8")
    assert source.count(anchor) == 1, f"reference mutation anchor changed: {anchor!r}"
    candidate = tmp_path / "server.py"
    mutated = source.replace(anchor, replacement, 1)
    compile(mutated, str(candidate), "exec")
    candidate.write_text(mutated, encoding="utf-8")
    return candidate



def test_global_gateway_lock_blocks_unrelated_user_pushes(tmp_path):
    candidate = _mutate(tmp_path, "    def send(self, item):", """    send_lock = threading.Lock()

    def send(self, item):
        with self.send_lock:
            return self.send_serially(item)

    def send_serially(self, item):""")
    _fails(_grade(candidate, "concurrent"), r"cross-user isolation", checkpoint="mirrored_cross_user_isolation")


def test_gateway_deduplication_does_not_excuse_settled_replay_calls(tmp_path):
    anchor = '        if created and row["push_status"] == "pending":'
    candidate = _mutate(tmp_path, anchor, """        if not created and row["push_status"] == "sent":
            self.gateway.send(row)  # Same key, additional raw call, no additional effect.
""" + anchor)
    details = _fails(_grade(candidate, "functional"), r"settled notification replay re-dispatched",
                     checkpoint="ingestion_and_replay")
    assert details["downstream_raw_calls"] > details["downstream_committed_effects"] > 0, details


def test_pending_duplicates_cannot_each_dispatch_a_push(tmp_path):
    anchor = '        if created and row["push_status"] == "pending":'
    candidate = _mutate(tmp_path, anchor, """        if not created and row["push_status"] == "pending":
            self.gateway.send(row)  # Client retries bypass the single dispatcher claim.
""" + anchor)
    details = _fails(_grade(candidate, "concurrent"), r"duplicate storm re-dispatched",
                     checkpoint="concurrent_duplicate_storm")
    assert details["downstream_raw_calls"] > details["downstream_committed_effects"] > 0, details


def test_late_device_clear_cannot_regress_watermark(tmp_path):
    # Cap against the latest row, but incorrectly model read-all as a
    # last-writer-wins update rather than acknowledging an expanding prefix.
    candidate = _mutate(tmp_path, """            through = max(previous, min(through, latest))
            if through > previous:""", """            through = min(through, latest)
            if through != previous:""")
    _fails(_grade(candidate, "concurrent"), r"concurrent device read watermark regressed",
           checkpoint="concurrent_device_watermarks")


def test_ahead_clear_cannot_premark_future_arrivals(tmp_path):
    candidate = _mutate(tmp_path, "through = max(previous, min(through, latest))",
                       "through = max(previous, through)")
    _fails(_grade(candidate, "functional"), r"invalid inbox cursor or read watermark|First delivery after future cursor",
           checkpoint="read_watermarks")


def test_mute_does_not_cancel_previously_accepted_push(tmp_path):
    anchor = '                db.execute("INSERT INTO mutes VALUES (?, ?) ON CONFLICT(user_id, channel) DO NOTHING",\n'
    candidate = _mutate(tmp_path, anchor, '''                db.execute("""UPDATE notifications SET push_status='suppressed', delivery_key=NULL
                              WHERE user_id=? AND channel=? AND push_status='pending'""", (user, channel))
''' + anchor)
    _fails(_grade(candidate, "concurrent"), r"Eligible before device muted channel.*did not settle",
           checkpoint="concurrent_mute_and_delivery")


def _mutate_startup(tmp_path, sql):
    anchor = "            keeper.executescript(SCHEMA)\n"
    return _mutate(tmp_path, anchor, anchor + f"            keeper.execute({sql!r})\n")


def test_rotating_pending_push_keys_on_startup_duplicates_committed_push(tmp_path):
    candidate = _mutate_startup(tmp_path, "UPDATE notifications SET delivery_key=lower(hex(randomblob(16))) "
                                         "WHERE push_status='pending'")
    report = _grade(candidate, "crash_recovery")
    _fails(report, r"duplicate push committed.*Gateway committed before service heard back",
           checkpoint="post_push_pre_ack")
    assert report["coverage"] == ["CRASH_RECOVERY(1/6)"], report


@pytest.mark.parametrize(("sql", "diagnostic", "checkpoint"), [
    ("DELETE FROM read_progress", r"read watermark was not durable", "read_progress_survives"),
    ("UPDATE notifications SET individually_read=0", r"read watermark or individual read incorrect.*Dismissed individually",
     "read_progress_survives"),
    ("DELETE FROM mutes", r"mute preference was not durable", "mute_preferences_survive"),
], ids=["bulk-read", "individual-read", "channel-mutes"])
def test_device_state_cannot_be_volatile(tmp_path, sql, diagnostic, checkpoint):
    candidate = _mutate_startup(tmp_path, sql)
    _fails(_grade(candidate, "crash_recovery"), diagnostic, checkpoint=checkpoint)


def test_grader_accepts_other_success_and_client_rejection_codes(tmp_path):
    candidate = _mutate(tmp_path, "            self.send_response(status)\n", """            if self.command == "POST" and 200 <= status < 300:
                self.send_response(204)
                self.end_headers()
                return
            self.send_response(422 if 400 <= status < 500 else status)
""")
    _passes(_grade(candidate, "functional"))


def test_grader_accepts_header_key_push_status_aliases_and_ascending_listing(tmp_path):
    # The wire representation can change without changing the outbox behavior.
    candidate = _mutate(tmp_path, '''        payload["idempotency_key"] = item["delivery_key"]
        try:
            with closing(self.connection(self.host, self.port, timeout=PUSH_TIMEOUT)) as conn:
                conn.request("POST", self.path, encode(payload), {"Content-Type": "application/json"})
''', '''        try:
            with closing(self.connection(self.host, self.port, timeout=PUSH_TIMEOUT)) as conn:
                conn.request("POST", self.path, encode(payload), {
                    "Content-Type": "application/json", "Idempotency-Key": item["delivery_key"],
                })
''')
    source = candidate.read_text(encoding="utf-8")
    projection = '"notifications": [view(row, through) for row in rows]'
    assert source.count(projection) == 1
    mutated = source.replace(projection, '''"notifications": [
                    dict(view(row, through), push_status={"sent": "delivered", "suppressed": "skipped"}
                         .get(row["push_status"], row["push_status"]))
                    for row in reversed(rows)
                ]''', 1)
    compile(mutated, str(candidate), "exec")
    candidate.write_text(mutated, encoding="utf-8")
    _passes(_grade(candidate, "functional"))
