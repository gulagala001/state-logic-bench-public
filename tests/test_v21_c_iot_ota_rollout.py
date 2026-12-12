"""Certify the public OTA prototype and its black-box v2.1 profiles."""

import json
import re
import time
from pathlib import Path

import pytest

from slb.http_services import get_http_service
from slb.http_services.iot_ota_rollout import _Gateway
from slb.scoring import _validate_report
from slb.v2.http_downstream_proxy import HttpDownstreamProxy
from slb.v2.track_c_http import HttpServiceContext, export_http_service_task, grade_http_service_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/c21_iot_ota_rollout_service"
STARTER = TASK / "starter/server.py"
REFERENCE = TASK / "reference/server.py"
CHECKPOINTS = {
    "functional": (
        "failure_threshold_and_staged_resume", "create_replay_and_validation",
        "transient_retry_preserves_receipts", "manual_pause_preserves_stage_budget_and_cancel",
    ),
    "concurrent": (
        "mirrored_cross_fleet_isolation", "concurrent_duplicate_create",
        "cancel_vs_flash_with_lost_reply", "cancel_vs_definitive_failure",
    ),
    "crash_recovery": (
        "before_first_flash", "after_flash_before_ack", "transient_gateway_outage",
        "manual_pause_with_progress", "failure_pause_with_history", "cancel_during_unacknowledged_flash",
    ),
}
PUBLIC = {
    "task_format": "v2_http_sqlite", "track": "C", "task_id": TASK.name,
    "origin_date": "2026-11-26", "family": "iot_ota_rollout_service", "tier": 3,
    "quadrant": "distributed_physical_control", "required_profiles": list(CHECKPOINTS),
    "spec_file": "intent.md",
}


def test_manifest_and_registry():
    metadata = json.loads((TASK / "task.json").read_text())
    assert metadata == ({k: value for k, value in PUBLIC.items() if k != "spec_file"} | {
        "http_service_spec": "iot_ota_rollout_service", "max_wall_seconds": 60.0, "private_anchor": False,
    })
    assert get_http_service(metadata["http_service_spec"]).crash_scenarios == CHECKPOINTS["crash_recovery"]


def test_export_is_leak_free(tmp_path):
    manifest = export_http_service_task(TASK, tmp_path)
    assert {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")} == {
        "intent.md", "server.py", "task_public.json",
    }
    assert (tmp_path / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()
    assert (tmp_path / "server.py").read_bytes() == STARTER.read_bytes() != REFERENCE.read_bytes()
    assert manifest == json.loads((tmp_path / "task_public.json").read_text()) == PUBLIC


def test_intent_line_count():
    assert 28 <= len((TASK / "intent.md").read_text().splitlines()) <= 36


@pytest.mark.parametrize("pattern", [
    r"\b(?:[1-5][0-9]{2}|[1-5]xx|http status(?: code)?s?)\b",
    r"\b(?:GET|POST|PUT|PATCH|DELETE)\s+`?/|```|^\s*\|.*\|\s*$",
    r"\b(?:wal|write[- ]ahead[- ]log|journal_mode|pragma|mutex|locking|begin\s+immediate|select\s+for\s+update)\b",
    r"\b(?:max_in_flight|crash_recovery|wall_seconds|peak_sqlite_bytes|reference/server\.py)\b",
    r"\b\d+(?:\.\d+)?\s*(?:µs|ms|s|secs?|seconds?|milliseconds?|[km]i?b|bytes?)\b",
])
def test_intent_does_not_dictate_the_solution(pattern):
    match = re.search(pattern, (TASK / "intent.md").read_text(), flags=re.IGNORECASE | re.MULTILINE)
    assert match is None, match.group()


def test_exported_starter_happy_path(tmp_path):
    public = tmp_path / "public"
    export_http_service_task(TASK, public)
    plan = dict(rollout_id="launch", fleet_id="store-floor", firmware_version="release-b",
                device_ids=["meter-east", "meter-west"], failure_threshold=1)
    with HttpDownstreamProxy() as ledger, _Gateway(ledger) as gateway:
        with HttpServiceContext(public / "server.py", tmp_path, gateway, time.monotonic() + 8) as ctx:
            assert ctx.request("GET", "/health") == (200, {"status": "ok"})
            status, row = ctx.request("POST", "/rollouts", plan)
            assert status == 201
            assert row == dict(plan, failure_count=0, status="completed", devices=row["devices"])
            assert ctx.request("GET", "/rollouts/launch") == (200, row)
            for key in plan["device_ids"]:
                device = row["devices"][key]
                assert device["status"] == "succeeded"
                assert gateway.receipts(("launch", key)) == {device["install_id"]}
            assert len(gateway.requests()) == ledger.committed_effects == 2


def _grade(candidate, profile):
    report = grade_http_service_task(TASK, candidate, profile=profile)
    _validate_report(report, 1)
    assert report["task_id"] == TASK.name and report["http_profile"] == profile, report
    assert report["official_eligible"] is False, report
    return report


def _assert_fail(report, diagnostic):
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0,
    ), report
    assert re.search(diagnostic, report["error"], re.IGNORECASE), report


@pytest.mark.parametrize("profile", CHECKPOINTS)
def test_reference_passes_all_profiles(profile):
    report = _grade(REFERENCE, profile)
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "PASS", "COMPLETED", 1,
    ), json.dumps(report)
    details = report["details"]
    assert tuple(details["checkpoints"]) == CHECKPOINTS[profile]
    assert details["peak_sqlite_bytes"] > 0
    assert 0 < details["downstream_committed_effects"] <= details["downstream_raw_calls"]
    if profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(6/6)"]
    if profile == "concurrent":
        assert set(details["isolation"]) == {"a_to_b", "b_to_a"}
        for window in details["isolation"].values():
            assert (window["delay_start"] <= window["probe_start"] <= window["read_end"] <=
                    window["create_end"] <= window["flash_end"] < window["delay_end"])


@pytest.mark.parametrize(("profile", "diagnostic"), [
    ("functional", r"breaker-.*did not reach paused"),
    ("concurrent", "cross-fleet isolation"),
    ("crash_recovery", r"read rollout before-first-flash-.*HTTP 404"),
])
def test_starter_fails_beyond_happy_path(profile, diagnostic):
    report = _grade(STARTER, profile)
    _assert_fail(report, diagnostic)
    assert report["details"]["downstream_raw_calls"] > 0


def _mutate(tmp_path, *edits):
    source = REFERENCE.read_text()
    for before, after in edits:
        assert source.count(before) == 1, before
        source = source.replace(before, after, 1)
    path = tmp_path / "server.py"
    compile(source, str(path), "exec")
    path.write_text(source)
    return path


def test_retry_reflashes_completed_device(tmp_path):
    mutant = _mutate(tmp_path, ("            row = self.snapshot(db, rollout_id)\n", """            if not created:
                # A retry restages completed installs with new gateway keys.
                db.execute(
                    "UPDATE devices SET status='pending', dispatch_key=lower(hex(randomblob(16))) "
                    "WHERE rollout_id=? AND status='succeeded' "
                    "AND (SELECT status FROM rollouts WHERE rollout_id=?)='completed'",
                    (rollout_id, rollout_id),
                )
                db.execute("UPDATE rollouts SET status='active' WHERE rollout_id=? AND status='completed'",
                           (rollout_id,))
            row = self.snapshot(db, rollout_id)
"""))
    report = _grade(mutant, "functional")
    _assert_fail(report, "retry (changed completed rollout state|of completed rollout reached the gateway)")
    assert report["details"]["checkpoints"] == ["failure_threshold_and_staged_resume"]


def test_ignoring_failure_threshold_does_not_pass(tmp_path):
    mutant = _mutate(tmp_path, ('elif failures - row["stage_baseline"] > row["failure_threshold"]:',
                                "elif False:  # Keep recording failures, but never trip the breaker."))
    _assert_fail(_grade(mutant, "functional"), r"breaker-.*did not reach paused")


def test_global_gateway_lock_blocks_sibling_fleets(tmp_path):
    mutant = _mutate(tmp_path, ("    def install(self, payload):", """    gateway_lock = threading.Lock()

    def install(self, payload):
        with self.gateway_lock:
            return self.serialized_install(payload)

    def serialized_install(self, payload):"""))
    _assert_fail(_grade(mutant, "concurrent"), "cross-fleet isolation")


def test_volatile_rollout_db_loses_progress_on_sigkill(tmp_path):
    mutant = _mutate(tmp_path,
                     ("        self.db_path = db_path", """        self.db_path = "file:rollouts?mode=memory&cache=shared"
        self.keeper = self.connect()"""),
                     ("sqlite3.connect(self.db_path, timeout=2, isolation_level=None)",
                      "sqlite3.connect(self.db_path, timeout=2, isolation_level=None, uri=True)"))
    report = _grade(mutant, "crash_recovery")
    _assert_fail(report, r"read rollout before-first-flash-.*HTTP 404")
    assert report["coverage"] == ["CRASH_RECOVERY(0/6)"]


def test_new_install_key_after_restart_repeats_ambiguous_flash(tmp_path):
    mutant = _mutate(tmp_path, ('            """)\n\n    def connect(self):',
                                '            """)\n'
                                '            db.execute("UPDATE devices SET dispatch_key=lower(hex(randomblob(16))) '
                                "WHERE status='in_flight'\")\n\n    def connect(self):"))
    report = _grade(mutant, "crash_recovery")
    _assert_fail(report, r"lost-flash-ack-.*expected 1 committed installs, got 2")
    assert report["coverage"] == ["CRASH_RECOVERY(1/6)"]


def test_cancelling_inflight_as_if_never_sent_is_rejected(tmp_path):
    mutant = _mutate(tmp_path, ("UPDATE devices SET status='cancelled', error=NULL WHERE rollout_id=? AND status='pending'",
                                "UPDATE devices SET status='cancelled', error=NULL WHERE rollout_id=? "
                                "AND status IN ('pending', 'in_flight')"))
    report = _grade(mutant, "concurrent")
    _assert_fail(report, "terminal result before the in-flight flash settled|expected succeeded")
    assert "cancel_vs_flash_with_lost_reply" not in report["details"]["checkpoints"]


def test_grader_accepts_other_success_and_conflict_codes(tmp_path):
    mutant = _mutate(tmp_path, ("            self.send_response(status)\n", """            if self.command == "POST" and 200 <= status < 300:
                self.send_response(204)
                self.end_headers()
                return
            self.send_response(422 if 400 <= status < 500 else status)
"""))
    report = _grade(mutant, "functional")
    assert report["verdict"] == "PASS", report


def test_grader_does_not_count_a_server_error_as_conflict(tmp_path):
    mutant = _mutate(tmp_path, ('raise Problem(409, "rollout ID already has a different plan")',
                                'raise Problem(503, "rollout ID already has a different plan")'))
    _assert_fail(_grade(mutant, "functional"), "conflicting rollout ID:.*HTTP 503")
