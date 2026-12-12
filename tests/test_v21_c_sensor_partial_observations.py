"""Candidate-only certification; don't add this task to snapshot or CLI discovery."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
from threading import Barrier
import time

import pytest

from slb import http_services
from slb.v2 import track_c_http
from slb.v2.http_downstream_proxy import HttpDownstreamProxy
from slb.v2.track_c_http import HttpServiceContext, export_http_service_task, grade_http_service_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/c21_sensor_partial_observations_service"
REFERENCE = TASK / "reference/server.py"
CHECKPOINTS = {
    "functional": ("merge_correct_and_window", "series_isolation", "safe_replay"),
    "concurrent": ("disjoint_field_writers", "atomic_point_view"),
    "crash_recovery": ("delivered_history_survives", "late_replay_survives_restart"),
}

def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def bundle():
    return TASK


def test_export_only_discloses_public_assets(bundle, tmp_path):
    exported = tmp_path / "public"
    exported_meta = export_http_service_task(bundle, exported)
    assert set(p.name for p in exported.iterdir()) == {"intent.md", "server.py", "task_public.json"}
    assert (exported / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()
    assert (exported / "server.py").read_bytes() == (TASK / "starter/server.py").read_bytes()
    assert len((exported / "intent.md").read_text().splitlines()) <= 36
    assert set(exported_meta).isdisjoint({"admission_status", "http_service_spec", "max_wall_seconds"})


def test_starter_is_a_working_one_report_prototype(bundle, tmp_path):
    exported = tmp_path / "public"
    export_http_service_task(bundle, exported)
    with HttpDownstreamProxy() as proxy, HttpServiceContext(
        exported / "server.py", tmp_path, proxy, time.monotonic() + 8,
    ) as ctx:
        payload = {"time": 72, "fields": {"temp": 20.2}, "report_id": "first"}
        assert ctx.request("POST", "/series/desk/points", payload)[0] == 201
        assert ctx.request("GET", "/series/desk/points?start=72&end=73") == (
            200, {"series": "desk", "points": [{"time": 72, "fields": {"temp": 20.2}}]},
        )


@pytest.mark.parametrize("profile", CHECKPOINTS)
def test_reference_passes_all_profiles(bundle, profile):
    report = grade_http_service_task(bundle, REFERENCE, profile=profile)
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "PASS", "COMPLETED", 1,
    ), report
    assert report["official_eligible"] is False
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert tuple(report["details"]["checkpoints"]) == CHECKPOINTS[profile]
    assert report["details"]["peak_sqlite_bytes"] > 0
    assert report["details"]["downstream_raw_calls"] == 0
    if profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(2/2)"]


def _logical_state(db_path):
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        readings = db.execute(
            "SELECT series, clock, name, value FROM fields ORDER BY series, clock, name"
        ).fetchall()
        receipts = db.execute(
            "SELECT series, report_id, payload FROM receipts ORDER BY series, report_id"
        ).fetchall()
    return readings, receipts


@pytest.mark.parametrize("profile", ("functional", "crash_recovery"))
def test_reference_grades_reproducibly_from_clean_isolated_state(
    bundle, tmp_path, monkeypatch, profile,
):
    submitted = tmp_path / "submitted.py"
    submitted.write_bytes(REFERENCE.read_bytes())
    pristine_source = submitted.read_bytes()
    archive = tmp_path / "prior_submission.sqlite3"
    with closing(sqlite3.connect(archive)) as db, db:
        db.execute("CREATE TABLE archived (value TEXT)")
        db.execute("INSERT INTO archived VALUES ('prior submission')")
    pristine_archive = archive.read_bytes()
    observed = []

    class CapturingContext(HttpServiceContext):
        def __enter__(self):
            self.started_empty = not self.db_path.exists()
            return super().__enter__()

        def __exit__(self, *exc):
            super().__exit__(*exc)
            # The server is no longer running. Inspect its test-owned temporary
            # SQLite database, before the runner removes the scratch directory.
            if self.db_path.is_file():
                observed.append(
                    (self.db_path, self.started_empty, _logical_state(self.db_path))
                )

    monkeypatch.setattr(track_c_http, "HttpServiceContext", CapturingContext)
    reports = [
        grade_http_service_task(bundle, submitted, profile=profile) for _ in range(2)
    ]
    for report in reports:
        assert (report["verdict"], report["termination_reason"], report["score"]) == (
            "PASS", "COMPLETED", 1,
        ), report
    assert reports[0]["coverage"] == reports[1]["coverage"]
    assert reports[0]["details"]["checkpoints"] == reports[1]["details"]["checkpoints"]
    assert len(observed) == 2
    (first_path, first_clean, first_state), (second_path, second_clean, second_state) = observed
    assert first_clean and second_clean and first_path != second_path
    assert all(first_state) and first_state == second_state
    assert submitted.read_bytes() == pristine_source
    assert archive.read_bytes() == pristine_archive


def mutant(tmp_path, anchor, replacement):
    source = REFERENCE.read_text()
    assert source.count(anchor) == 1
    path = tmp_path / "mutant.py"
    changed = source.replace(anchor, replacement)
    compile(changed, str(path), "exec")
    path.write_text(changed)
    return path


def fails(report, reason):
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0,
    ), report
    assert reason in report["error"], report


def test_whole_row_replacement_is_rejected(bundle, tmp_path):
    anchor = "            db.executemany("
    changed = mutant(tmp_path, anchor, (
        '            db.execute("DELETE FROM fields WHERE series=? AND clock=?", (series, clock))\n' + anchor
    ))
    fails(grade_http_service_task(bundle, changed), "partial readings must merge")


def test_acknowledgment_without_recorded_fields_is_rejected(bundle, tmp_path):
    # Preserve receipt handling and the success response, but omit every
    # reading. This distinguishes acknowledged I/O from a durable outcome.
    changed = mutant(
        tmp_path,
        "((series, clock, name, canonical(value)) for name, value in fields.items()),",
        "(),",
    )
    fails(grade_http_service_task(bundle, changed), "partial readings must merge")


def test_timestamp_only_grouping_is_rejected(bundle, tmp_path):
    # Ignore series while storing and loading points, but keep receipt
    # identity intact so the failure reveals contaminated history.
    changed = mutant(tmp_path, "((series, clock, name,", '(("all-sensors", clock, name,')
    before = "                (series, start, end),"
    content = changed.read_text()
    assert content.count(before) == 1
    changed.write_text(content.replace(before, '                ("all-sensors", start, end),'))
    fails(grade_http_service_task(bundle, changed), "second series should be readable")


def test_volatile_receipt_cache_only_fails_after_restart(bundle, tmp_path):
    # It passes both sequential and concurrent deduplication while alive, but
    # cannot recognize an old retry after loss of the in-memory receipt cache.
    before = '        self.filename = filename\n'
    after = before + '        with closing(self.connect()) as db, db:\n'
    after += '            if db.execute("SELECT 1 FROM sqlite_master WHERE name=\'receipts\'").fetchone():\n'
    after += '                db.execute("DELETE FROM receipts")\n'
    changed = mutant(tmp_path, before, after)
    assert grade_http_service_task(bundle, changed)["verdict"] == "PASS"
    fails(grade_http_service_task(bundle, changed, profile="crash_recovery"),
          "receipt must survive restart")



def test_storage_layer_without_network_merges_concurrent_reports(tmp_path):
    module = load_module(REFERENCE, "slb_sensor_reference_store")
    store = module.Store(tmp_path / "history.sqlite3")
    assert store.put("north", 17, {"temp": 10, "humidity": 60}, "seed") is True
    gate = Barrier(8)

    def submit(i):
        gate.wait(timeout=4)
        series = "north" if i < 4 else "south"
        return store.put(series, 17, {f"probe{i}": i}, f"report-{i}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(submit, range(8)))
    north = {"temp": 10, "humidity": 60} | {f"probe{i}": i for i in range(4)}
    south = {f"probe{i}": i for i in range(4, 8)}
    assert store.history("north", 17, 18) == [{"time": 17, "fields": north}]
    assert store.history("south", 17, 18) == [{"time": 17, "fields": south}]
    assert store.history("south", 16, 17) == []
    assert store.put("north", 17, {"temp": 12}, "correction") is True
    assert store.put("north", 17, {"humidity": 60, "temp": 10}, "seed") is False
    with pytest.raises(module.Conflict, match="report ID"):
        store.put("north", 17, {"temp": 88}, "seed")
    assert store.history("north", 17, 18) == [{"time": 17, "fields": north | {"temp": 12}}]


def test_storage_layer_without_network_survives_sigkill(tmp_path):
    filename = tmp_path / "restart.sqlite3"
    script = """
import runpy
import sys

store = runpy.run_path(sys.argv[1])["Store"](sys.argv[2])
assert store.put("inside", 41, {"temp": 6, "rssi": 11}, "batch-1") is True
assert store.put("inside", 41, {"temp": 9}, "corrected") is True
assert store.put("outside", 41, {"rssi": 31}, "batch-1") is True
print("committed", flush=True)
sys.stdin.read()
"""
    with subprocess.Popen(
        [sys.executable, "-B", "-c", script, str(REFERENCE), str(filename)],
        stdout=subprocess.PIPE, stdin=subprocess.PIPE,
    ) as child:
        assert child.stdout is not None
        # A failed child signals EOF, and a stuck child cannot hold the suite
        # because the readiness read has a wall-clock deadline.
        try:
            from select import select

            ready, _, _ = select([child.stdout], [], [], 6)
            assert ready and child.stdout.readline() == b"committed\n"
        finally:
            if child.poll() is None:
                os.kill(child.pid, signal.SIGKILL)
            status = child.wait(timeout=4)
        assert status == -signal.SIGKILL
    module = load_module(REFERENCE, "slb_sensor_reference_after_kill")
    store = module.Store(filename)
    assert store.put("inside", 41, {"rssi": 11, "temp": 6}, "batch-1") is False
    assert store.history("inside", 0, 100) == [{"time": 41, "fields": {"temp": 9, "rssi": 11}}]
    assert store.history("outside", 0, 100) == [{"time": 41, "fields": {"rssi": 31}}]
