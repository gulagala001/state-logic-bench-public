"""Keep the research panel runnable without rolling or restating Active 48."""

import json
from collections import Counter
from pathlib import Path

from slb.runner import SuiteRunConfig, _discover_scheduled_items
from slb.snapshot import build_snapshot_from_tasks_dir, load_snapshot


ROOT = Path(__file__).resolve().parents[1] / "examples"
TASKS = ROOT / "tasks_v3_1"
SNAPSHOT = ROOT / "snapshots/v3.1-candidate-r2.public.json"


def test_candidate_is_a_distinct_balanced_panel(tmp_path):
    snap = load_snapshot(SNAPSHOT)
    live = build_snapshot_from_tasks_dir(TASKS, snapshot_version="v3.1-candidate-r2", created_date="2026-12-12")
    assert snap.snapshot_sha256 == live.snapshot_sha256
    assert live.public_view() == json.loads(SNAPSHOT.read_text())
    cfg = SuiteRunConfig(TASKS, tmp_path, tracks=("B", "C", "A1", "A2"), snapshot_path=SNAPSHOT,
                         track_a_joint=True, track_c_joint=True)
    jobs, _, _ = _discover_scheduled_items(cfg)
    assert Counter((job.track, job.language) for job in jobs) == Counter(
        (part, language) for part in cfg.tracks for language in ("python", "typescript", "rust", "go")
    )
    ids = {job.task_id for job in jobs}
    assert len(ids) == 12
    assert ids == {p.name for p in TASKS.iterdir() if p.is_dir()}
    published = load_snapshot(ROOT / "snapshots/v2027.03.0.public.json")
    assert ids.isdisjoint(e.task_id for e in published.entries)
    for task_id in ids:
        path = TASKS / task_id
        meta = json.loads((path / "task.json").read_text())
        if meta["track"] == "A":
            assert meta["a1"]["mode"] == "exec_repro"
            assert meta["provenance"]["upstream_url"].startswith("https://github.com/")
            assert meta["a2"]["f2p_tests"] and meta["a2"]["p2p_tests"]
        else:
            assert "https://" in (path / "sources.md").read_text()
            if meta["track"] == "B":
                assert len((path / "prompt.md").read_text().splitlines()) <= 16
                assert len({p.read_bytes() for p in path.rglob("reference*") if p.is_file()}) >= 2
            else:
                assert all((path / p).is_dir() for p in ("starter", "reference_a", "reference_b"))
                assert len([p for p in (path / "starter").rglob("*") if p.is_file()]) >= 2
