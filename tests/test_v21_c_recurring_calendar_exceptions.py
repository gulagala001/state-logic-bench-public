import json
import runpy
import shutil
import socket
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slb import http_services
from slb.v2.http_downstream_proxy import HttpDownstreamProxy
from slb.v2.track_c_http import HttpServiceContext, export_http_service_task, grade_http_service_task


TASK = Path(__file__).resolve().parents[1] / (
    "examples/tasks_v2_1/c21_recurring_calendar_exception_service"
)
STARTER = TASK / "starter/server.py"
REFERENCE = TASK / "reference/server.py"


@pytest.fixture
def staged_bundle():
    return TASK


@pytest.fixture
def localhost():
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", 0))
        except PermissionError as error:
            pytest.skip(f"executor disallows loopback listener: {error}")


def test_export_ships_only_intent_and_working_client_shapes(staged_bundle, tmp_path):
    public = tmp_path / "public"
    manifest = export_http_service_task(staged_bundle, public)
    assert {p.name for p in public.iterdir()} == {"intent.md", "server.py", "task_public.json"}
    assert manifest["spec_file"] == "intent.md"
    assert "http_service_spec" not in manifest
    assert (public / "server.py").read_bytes() == STARTER.read_bytes()
    assert 24 <= len((public / "intent.md").read_text().splitlines()) <= 38


def test_reference_persists_single_edits_in_sqlite_without_loopback(tmp_path):
    code = runpy.run_path(str(REFERENCE))
    database = tmp_path / "local.sqlite"
    calendar = code["Calendar"](database)
    calendar.create({"id": "review", "title": "Review", "tzid": "America/New_York",
                     "local_start": "2026-03-02T09:00", "count": 3})
    calendar.edit("review", "2026-03-02T09:00", {"start": "2026-03-07T18:30Z"})
    calendar.edit("review", "2026-03-16T09:00", {"cancelled": True})
    reopened = code["Calendar"](database)
    _, body = reopened.list(datetime(2026, 3, 1, tzinfo=UTC), datetime(2026, 3, 22, tzinfo=UTC))
    assert [(row["occurrence_id"], row["start"]) for row in body["occurrences"]] == [
        ("2026-03-02T09:00", "2026-03-07T13:30:00-05:00"),
        ("2026-03-09T09:00", "2026-03-09T09:00:00-04:00"),
    ]


def test_starter_runs_single_week_create_list_and_cancel(localhost, tmp_path):
    with HttpDownstreamProxy() as proxy:
        with HttpServiceContext(STARTER, tmp_path, proxy, time.monotonic() + 8) as ctx:
            data = {"id": "review", "title": "Review", "tzid": "UTC",
                    "local_start": "2026-03-02T09:00", "count": 1}
            assert ctx.request("POST", "/series", data)[0] == 201
            window = "/occurrences?from=2026-03-01T00:00Z&until=2026-03-05T00:00Z"
            status, body = ctx.request("GET", window)
            assert status == 200 and len(body["occurrences"]) == 1
            assert ctx.request("PUT", "/series/review/occurrences/2026-03-02T09:00",
                               {"cancelled": True})[0] == 200
            assert ctx.request("GET", window) == (200, {"occurrences": []})


@pytest.mark.parametrize("profile,points", [
    ("functional", ("wall_time_across_dst", "single_move_between_query_windows",
                    "repeat_move_and_cancel_same_identity")),
    ("concurrent", ("concurrent_distinct_instances_and_shared_time",)),
    ("crash_recovery", ("confirmed_move_and_cancel", "confirmed_second_edit_after_restart")),
])
def test_reference_passes_production_grader(localhost, staged_bundle, profile, points):
    report = grade_http_service_task(staged_bundle, REFERENCE, profile=profile)
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report.get("error", report)
    assert tuple(report["details"]["checkpoints"]) == points, report
    assert report["official_eligible"] is False and report["details"]["peak_sqlite_bytes"] > 0, report
    if profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(2/2)"], report


@pytest.mark.parametrize("before,after,diagnostic", [
    ("scheduled = local_instant(local, zone)",
     "scheduled = local_instant(first, zone) + (local - first)",
     "DST wall time must stay at nine"),
    ("exception_key = token",
     "exception_key = target.astimezone(zone).replace(tzinfo=None).isoformat(timespec='minutes') if target else token",
     "moved meeting must appear under its original occurrence ID"),
])
def test_deliberate_wrong_implementation_is_rejected(
    localhost, staged_bundle, tmp_path, before, after, diagnostic,
):
    source = REFERENCE.read_text()
    assert source.count(before) == 1
    mutated = tmp_path / "mutated.py"
    mutated.write_text(source.replace(before, after, 1), encoding="utf-8")
    report = grade_http_service_task(staged_bundle, mutated, profile="functional")
    assert (report["verdict"], report["termination_reason"]) == ("FAIL", "COUNTEREXAMPLE_FOUND"), report
    assert diagnostic in report["error"], report


def test_acknowledged_in_memory_edits_fail_restart_gate(localhost, staged_bundle, tmp_path):
    # Deliberately preserve the live HTTP behavior, but keep the exceptions
    # solely in process memory while series rows remain durable in SQLite.
    source = REFERENCE.read_text()
    with_volatile_edits = {
        "        self.path = path": (
            "        self.path = path\n        self.volatile_edits = {}"
        ),
        '            db.execute(\n                """INSERT INTO exceptions VALUES (?, ?, ?) ON CONFLICT(series_id, original)\n'
        '                   DO UPDATE SET new_utc=excluded.new_utc""",\n'
        '                (key, exception_key, target.isoformat() if target is not None else None),\n'
        '            )': "            self.volatile_edits[key, exception_key] = target",
        '            all_changes = db.execute("SELECT series_id, original, new_utc FROM exceptions").fetchall()\n'
        "        changes = {(key, token): instant(value) if value is not None else None\n"
        "                   for key, token, value in all_changes}": (
            "            changes = self.volatile_edits.copy()"
        ),
    }
    for before, after in with_volatile_edits.items():
        assert source.count(before) == 1
        source = source.replace(before, after, 1)

    mutant = tmp_path / "volatile_edits.py"
    compile(source, str(mutant), "exec")
    mutant.write_text(source, encoding="utf-8")

    live = grade_http_service_task(staged_bundle, mutant, profile="functional")
    assert (live["verdict"], live["termination_reason"]) == ("PASS", "COMPLETED"), live
    recovered = grade_http_service_task(staged_bundle, mutant, profile="crash_recovery")
    assert (recovered["verdict"], recovered["termination_reason"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND",
    ), recovered
    assert recovered["coverage"] == ["CRASH_RECOVERY(0/2)"], recovered
    assert "acknowledged move and cancellation must survive abrupt restart" in recovered["error"], recovered


def test_starter_fails_reference_quality_gate(localhost, staged_bundle):
    report = grade_http_service_task(staged_bundle, STARTER, profile="functional")
    assert (report["verdict"], report["termination_reason"]) == ("FAIL", "COUNTEREXAMPLE_FOUND"), report
    assert "DST wall time must stay at nine" in report["error"], report
