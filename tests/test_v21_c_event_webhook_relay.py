import json
import re
import time
from pathlib import Path

import pytest

from slb.http_services.event_webhook_relay import _Event, _Receiver
from slb.v2.http_downstream_proxy import HttpDownstreamProxy
from slb.v2.track_c_http import HttpServiceContext, export_http_service_task, grade_http_service_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/c21_event_webhook_relay_service"
STARTER = TASK / "starter/server.py"
REFERENCE = TASK / "reference/server.py"
CHECKPOINTS = {
    "functional": ("delivery_and_duplicate", "pause_and_resume", "dead_letter_and_replay", "transient_retry"),
    "concurrent": ("mirrored_cross_tenant_isolation", "duplicate_event_storm", "pause_vs_accept",
                   "concurrent_burst_progress"),
    "crash_recovery": ("pre_deliver", "post_deliver_pre_ack", "downstream_500_retry",
                       "paused_tenant_survives_restart", "dead_letter_replay_after_restart",
                       "post_recovery_isolation"),
}


def test_export_is_leak_free(tmp_path):
    manifest = export_http_service_task(TASK, tmp_path)
    assert {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")} == {
        "intent.md", "server.py", "task_public.json",
    }
    assert (tmp_path / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()
    assert (tmp_path / "server.py").read_bytes() == STARTER.read_bytes()
    assert manifest == json.loads((tmp_path / "task_public.json").read_text()) == {
        "task_format": "v2_http_sqlite",
        "track": "C",
        "task_id": TASK.name,
        "origin_date": "2026-11-25",
        "family": "event_webhook_relay_service",
        "tier": 3,
        "quadrant": "distributed_physical_control",
        "required_profiles": list(CHECKPOINTS),
        "spec_file": "intent.md",
    }


def test_intent_is_short_and_not_a_specification():
    intent = (TASK / "intent.md").read_text()
    assert 24 <= len(intent.splitlines()) <= 38
    for pattern in (
        r"\b(?:[1-5][0-9]{2}|[1-5]xx|http status(?: code)?s?)\b",
        r"\b(?:GET|POST|PUT|PATCH|DELETE)\s+`?/|\bidempotency[-_ ]key\b",
        r"\b(?:WAL|write[- ]ahead[- ]log|journal_mode|pragma|mutex|locking|begin\s+immediate|"
        r"select\s+for\s+update|global[- ]lock|per[- ]\w+[- ]lock)\b",
        r"\b(?:max_in_flight|crash_recovery|wall_seconds|peak_sqlite_bytes|reference/server\.py)\b|"
        r"\b\d+(?:\.\d+)?\s*(?:µs|ms|s|secs?|seconds?|milliseconds?|[km]i?b|bytes?)\b",
        r"```|^\s*\|.*\|\s*$",
    ):
        match = re.search(pattern, intent, flags=re.IGNORECASE | re.MULTILINE)
        assert match is None, match.group()


def test_exported_starter_works_on_happy_path(tmp_path):
    public = tmp_path / "public"
    export_http_service_task(TASK, public)
    event = _Event("acme", "ready-01")
    queued = _Event(event.tenant, "ready-02")
    with HttpDownstreamProxy() as ledger, _Receiver(ledger) as receiver:
        with HttpServiceContext(public / "server.py", tmp_path, receiver, time.monotonic() + 8) as ctx:
            assert ctx.request("GET", "/health") == (200, {"status": "ok"})
            body = dict(event_id=event.event_id, topic=event.topic, payload=event.payload)
            status, snap = ctx.request("POST", event.events_path, body)
            assert status == 201
            assert snap == dict(body, tenant_id=event.tenant, status="delivered", attempts=1,
                                max_attempts=3, delivery_id=snap["delivery_id"], last_error=None)
            assert snap["delivery_id"] and ctx.request("GET", event.path) == (200, snap)
            assert ctx.request("GET", event.events_path) == (
                200, {"tenant_id": event.tenant, "paused": False, "events": [snap]},
            )
            assert ctx.request("POST", "/tenants/acme/pause", {})[0] == 200
            assert ctx.request("POST", queued.events_path, dict(
                event_id=queued.event_id, topic=queued.topic, payload=queued.payload,
            ))[1]["status"] == "queued"
            assert receiver.raw(queued) == 0
            assert ctx.request("POST", "/tenants/acme/resume", {})[0] == 200
            assert ctx.request("GET", queued.path)[1]["status"] == "delivered"
        assert receiver.raw() == ledger.committed_effects == 2


def _grade(candidate, profile):
    report = grade_http_service_task(TASK, candidate, profile=profile)
    assert report["task_id"] == TASK.name and report["http_profile"] == profile, report
    assert report["official_eligible"] is False, report
    return report


def _fails(report, diagnostic):
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0,
    ), report
    assert re.search(diagnostic, report["error"], re.IGNORECASE), report


@pytest.mark.parametrize("profile", CHECKPOINTS)
def test_reference_passes_all_profiles(profile):
    report = _grade(REFERENCE, profile)
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    details = report["details"]
    assert tuple(details["checkpoints"]) == CHECKPOINTS[profile]
    assert 0 < details["downstream_committed_effects"] <= details["downstream_raw_calls"]
    assert 0 < details["peak_sqlite_bytes"]
    if profile == "concurrent":
        assert set(details["isolation"]) == {"a_to_b", "b_to_a"}
        assert details["burst_completed_during_delay"] >= 6
    if profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(6/6)"]
        assert set(details["isolation"]) == {"after_recovery"}
    for window in details.get("isolation", {}).values():
        assert window["delay_start"] <= window["probe_start"] <= window["probe_end"] < window["delay_end"]


@pytest.mark.parametrize(("profile", "diagnostic"), [
    ("concurrent", "cross-tenant isolation"),
    ("crash_recovery", "read event pre-deliver:.*404"),
])
def test_starter_fails_beyond_happy_path(profile, diagnostic):
    report = _grade(STARTER, profile)
    _fails(report, diagnostic)
    assert report["details"]["downstream_raw_calls"] > 0, report


def _mutate(tmp_path, before, after):
    source = REFERENCE.read_text()
    assert source.count(before) == 1, before
    changed = source.replace(before, after, 1)
    path = tmp_path / "server.py"
    compile(changed, str(path), "exec")
    path.write_text(changed)
    return path


def test_serializing_outbound_calls_fails_isolation(tmp_path):
    mutant = _mutate(tmp_path, "    def send(self, event):", """    send_lock = threading.Lock()

    def send(self, event):
        with self.send_lock:
            return self.serialized_send(event)

    def serialized_send(self, event):""")
    _fails(_grade(mutant, "concurrent"), "cross-tenant isolation")


@pytest.mark.parametrize("profile", ["functional", "crash_recovery"])
def test_delivering_while_paused_fails(tmp_path, profile):
    mutant = _mutate(tmp_path, "AND NOT t.paused", "")
    _fails(_grade(mutant, profile), "paused tenant should")


def test_replaying_delivered_event_fails(tmp_path):
    mutant = _mutate(tmp_path, 'if row["status"] != "dead_letter":',
                     'if row["status"] not in {"dead_letter", "delivered"}:')
    _fails(_grade(mutant, "functional"), "replaying an already-delivered event")


def test_rotating_delivery_key_on_restart_repeats_committed_delivery(tmp_path):
    anchor = """            db.execute("UPDATE events SET status='queued', due=0 WHERE status='delivering'")"""
    mutant = _mutate(tmp_path, anchor, """            db.execute("UPDATE events SET delivery_key=lower(hex(randomblob(16))) WHERE status='delivering'")
""" + anchor)
    report = _grade(mutant, "crash_recovery")
    _fails(report, "expected one committed delivery for post-deliver, got 2")
    assert report["details"]["checkpoints"] == ["pre_deliver"]


def test_alternative_success_and_conflict_codes_are_accepted(tmp_path):
    mutant = _mutate(tmp_path, '            self.send_response(status)\n', """            if self.command == "POST" and 200 <= status < 300:
                self.send_response(204)
                self.end_headers()
                return
            self.send_response(422 if 400 <= status < 500 else status)
""")
    report = _grade(mutant, "functional")
    assert report["verdict"] == "PASS", report


def test_server_errors_do_not_count_as_conflict_rejection(tmp_path):
    mutant = _mutate(tmp_path, 'raise Problem(409, "event ID already belongs to a different event")',
                     'raise Problem(503, "event ID already belongs to a different event")')
    _fails(_grade(mutant, "functional"), "conflicting event ID: expected client rejection, got HTTP 503")
