"""Regression coverage for snapshot retirement and the rolling leaderboards."""

import json
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from slb.cli import main
from slb.scoring import summarize_reports
from slb.snapshot import (
    SnapshotEntry,
    build_snapshot,
    build_snapshot_from_tasks_dir,
    create_snapshot_revision,
    load_snapshot,
)

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
RETIRED_B = "b21_meeting_room_booking_arbiter"
ACTIVE_B = "b21_edge_cache_revalidation_engine"
PAIRED_A = "a21_oss_tornado_tcpclient_cancel_leak"


@pytest.mark.parametrize(("name", "sha"), [
    ("v2026.12.0.public.json", "06d49e0c6acc34a12f7b4218a6ce299457f869acc6b8f3293df78cc786a74e06"),
    ("v2026.12.1.public.json", "0abd58ce7640e9f0d09f0acf95d887c45b0ff76f97aee098902a0c212278ed1a"),
    ("v2027.01.0_delta.public.json", "3fccb284084956a7f9fb90d9fc5fcb38e13b249e7d7144b0313a9c4354e4499e"),
    ("v2027.01.0.public.json", "7846c7585adff28a9879e45a75ecdf479cdf0648a3fa503411e94e56b97263d1"),
])
def test_frozen_snapshot_sha_unchanged(name, sha):
    # Historical public manifests may declare their admin hash. Pin the hash
    # actually returned by load_snapshot, rather than the declared field.
    snapshot = load_snapshot(EXAMPLES / "snapshots" / name)
    assert snapshot.snapshot_sha256 == sha
    assert all("retired_reason" not in e.to_dict() for e in snapshot.entries)


@pytest.mark.parametrize("reason", ["", " ", " graduated_all_pass", "cohort_rotation\n", 1])
def test_retired_reason_requires_canonical_string(reason):
    with pytest.raises(ValueError, match="retired_reason"):
        SnapshotEntry("task", "B", "family", 1, "test", "2026-11-26", "a" * 64, retired=True, retired_reason=reason)


def test_retired_reason_requires_retired_and_is_bound_to_snapshot():
    entry = SnapshotEntry("task", "B", "family", 1, "test", "2026-11-26", "a" * 64)
    with pytest.raises(ValueError, match="retired=True"):
        replace(entry, retired_reason="cohort_rotation")
    legacy = replace(entry, retired=True)
    retired = replace(legacy, retired_reason="custom_reason")
    assert "retired_reason" not in legacy.to_dict()
    assert retired.to_dict()["retired_reason"] == "custom_reason"
    common = {"snapshot_version": "test", "created_date": "2026-11-26"}
    assert build_snapshot(entries=[retired], **common).snapshot_sha256 != build_snapshot(entries=[legacy], **common).snapshot_sha256


@pytest.fixture
def task_root(tmp_path):
    root = tmp_path / "tasks"
    for task_id in (ACTIVE_B, RETIRED_B):
        shutil.copytree(EXAMPLES / "tasks_v2_1" / task_id, root / task_id)
    return root


def test_snapshot_cli_retires_pair_and_preserves_public_history(task_root, tmp_path, capsys):
    shutil.copytree(EXAMPLES / "tasks_v2_1" / PAIRED_A, task_root / PAIRED_A)
    base = build_snapshot_from_tasks_dir(task_root, snapshot_version="base")
    admin, public = tmp_path / "admin.json", tmp_path / "public.json"
    base_args = ["snapshot", "--tasks-dir", str(task_root), "--version", "rolling"]
    assert main(base_args + ["--retire-id", "does_not_exist"]) == 2
    assert "Unknown retired_ids" in capsys.readouterr().err
    assert main(base_args + [
        "--retire-id", PAIRED_A, "--retire-id", RETIRED_B, "--retired-reason", "graduated_all_pass",
        "--private-anchors", ACTIVE_B, "--out", str(admin), "--public-out", str(public),
    ]) == 0
    data = json.loads(capsys.readouterr().out)
    assert (data["active_entry_count"], data["retired_entry_count"]) == (1, 3)
    snapshot = load_snapshot(admin)
    pairs = [e for e in snapshot.entries if e.task_id == PAIRED_A]
    assert {e.track for e in pairs} == {"A1", "A2"}
    assert all(e.retired and e.retired_reason == "graduated_all_pass" for e in pairs)
    assert [e.content_sha256 for e in snapshot.entries] == [e.content_sha256 for e in base.entries]
    assert {e.task_id for e in load_snapshot(public).entries} == {PAIRED_A, RETIRED_B}
    assert json.loads(public.read_text())["retired_entry_count"] == 3

    revised = create_snapshot_revision(
        base, revised_version="revision", retired_ids=[PAIRED_A],
        retired_reason="cohort_rotation", revision_notes="Rotate paired task",
    )
    assert revised.parent_snapshot_sha256 == base.snapshot_sha256
    assert [e for e in revised.entries if e.retired] == [replace(e, retired_reason="cohort_rotation") for e in pairs]


@pytest.mark.parametrize("include_retired", [False, True])
def test_run_snapshot_retirement_and_tmp_warning(task_root, tmp_path, capsys, include_retired):
    snapshot = build_snapshot_from_tasks_dir(task_root, snapshot_version="rolling", retired_ids=[RETIRED_B])
    manifest = tmp_path / "snapshot.json"
    manifest.write_text(json.dumps(snapshot.to_dict()))
    harness = tmp_path / "copy_reference.py"
    harness.write_text(
        "import os, pathlib, shutil, sys\n"
        f"refs = sorted((pathlib.Path({str(task_root)!r}) / os.environ['SLB_TASK_ID'] / 'references').glob('reference*.py'))\n"
        "shutil.copy(refs[0], sys.argv[1])\n"
    )
    with TemporaryDirectory(prefix="slb-rolling-test-", dir="/tmp") as tmp:
        # A symlinked parent should still trigger detection of the resolved path.
        alias = tmp_path / "out-parent"
        alias.symlink_to(tmp, target_is_directory=True)
        out = alias / "out"
        args = [
            "run", "--snapshot", str(manifest), "--tasks-dir", str(task_root), "--out", str(out),
            "--tracks", "B", "--contestant-cmd", json.dumps([sys.executable, str(harness), "{output_path}"]),
            "--model", "offline-reference", "--harness", "test", "--quiet",
        ]
        assert main(args + (["--include-retired"] if include_retired else [])) == 0
        captured = capsys.readouterr()
        assert len(captured.err.splitlines()) == 1
        assert "--out resolves to temporary storage" in captured.err
        summary = json.loads(captured.out)
        assert json.loads((out / "summary.json").read_text()) == summary
        assert summary["runner_stats"]["ephemeral_out_warning"] is True
        expected = {ACTIVE_B, RETIRED_B} if include_retired else {ACTIVE_B}
        assert set(summary["tracks"]["B"]["full_snapshot"]["task_ids"]) == expected
        assert summary["baseline_full"]["complete"] is include_retired
        assert summary["runner_stats"]["scheduled_items"] == len(expected)
        assert {f.name for f in (out / "reports" / "B").glob("*.json")} == {f"{tid}.report.json" for tid in expected}


def test_summarize_cli_dual_outputs_and_complete_baseline(tmp_path, capsys):
    active_a = SnapshotEntry("active_pair", "A1", "family", 2, "test", "2026-11-26", "a" * 64)
    retired_a = replace(active_a, task_id="retired_pair", retired=True, retired_reason="graduated_all_pass")
    snapshot = build_snapshot(snapshot_version="rolling", entries=[
        active_a, replace(active_a, track="A2"), retired_a, replace(retired_a, track="A2"),
    ])
    manifest = tmp_path / "snapshot.json"
    manifest.write_text(json.dumps(snapshot.to_dict()))
    reports = []
    for e in snapshot.entries:
        passed = e.retired or e.track == "A1"
        coverage = ["A1_CERTIFIED(pos=1,neg=1,unknown_excluded=0)"] if e.track == "A1" else [
            f"A2_F2P({int(passed)}/1)", "A2_P2P(1/1)",
        ]
        report = {
            "task_id": e.task_id, "track": e.track, "family": e.family, "origin_date": e.origin_date,
            "tier": e.tier, "quadrant": e.quadrant, "content_sha256": e.content_sha256,
            "verdict": "PASS" if passed else "FAIL", "coverage": coverage,
            "termination_reason": "COMPLETED" if passed else "COUNTEREXAMPLE_FOUND",
        }
        reports.append(report)
        (tmp_path / f"{e.task_id}-{e.track}.json").write_text(json.dumps(report))

    reports_paths = [str(p) for p in sorted(tmp_path.glob("*-A[12].json"))]
    args = ["summarize", "--snapshot", str(manifest), "--require-content-digest", "--reports", *reports_paths]
    assert main(args) == 0
    active = json.loads(capsys.readouterr().out)
    assert active["leaderboard_view"] == "active"
    assert active["overall"]["task_count"] == 1
    assert active["tracks"]["A"]["full_snapshot"]["micro_avg"] == 0.0
    baseline = active["baseline_full"]
    assert baseline["overall"]["task_count"] == 2
    assert baseline["overall"]["micro_avg"] == 0.5
    assert baseline["by_track"]["A1"]["full_snapshot"]["micro_avg"] == 1.0
    assert baseline["joint"]["A"]["full_snapshot"]["micro_avg"] == 0.5

    assert main(args + ["--include-retired"]) == 0
    full = json.loads(capsys.readouterr().out)
    assert full["leaderboard_view"] == "baseline_full"
    assert full["overall"] == baseline["overall"]
    assert full["active"] == active["active"]
    markdown = tmp_path / "summary.md"
    assert main(args + ["--format", "markdown", "--out", str(markdown)]) == 0
    rendered = capsys.readouterr().out
    assert "## Active Leaderboard (Primary View)" in rendered
    assert "## Baseline Full Leaderboard" in rendered
    assert "50.0%" in rendered and markdown.read_text() == rendered

    active_reports = [r for r in reports if r["task_id"] == active_a.task_id]
    incomplete = summarize_reports(iter(active_reports), snapshot=snapshot)["baseline_full"]
    assert not incomplete["complete"] and incomplete["overall"] is None
    assert set(incomplete["missing_reports"]) == {("A1", retired_a.task_id), ("A2", retired_a.task_id)}
    with pytest.raises(ValueError, match="Snapshot incomplete"):
        summarize_reports(active_reports, snapshot=snapshot, include_retired=True)
    with pytest.raises(ValueError, match="stale pre-revision report"):
        summarize_reports([*active_reports, {**reports[1], "content_sha256": "b" * 64}], snapshot=snapshot)

    old_snapshot = build_snapshot(snapshot_version="old", entries=[active_a, replace(active_a, track="A2")])
    assert summarize_reports(active_reports, snapshot=old_snapshot) == summarize_reports(
        active_reports, snapshot_version="old", expected_roster=old_snapshot.expected_roster(),
    )
