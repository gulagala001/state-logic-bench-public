"""Refresh the reviewed bilingual catalog using the frozen public snapshot only."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from slb.snapshot import load_snapshot

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / "web/src/data/tasks.json"
SNAPSHOT = ROOT / "examples/snapshots/v2027.03.0.public.json"


def refresh(current: dict) -> dict:
    snap = load_snapshot(SNAPSHOT)
    if any(e.is_private_anchor for e in snap.entries):
        raise ValueError("The catalog accepts public entries only")
    entries = {e.task_id: e for e in snap.entries}
    curated = current["tasks"]
    if len(curated) != len(entries) or {t["task_id"] for t in curated} != entries.keys():
        raise ValueError("Add exactly one reviewed bilingual entry for each public task before syncing")
    tasks = []
    for index, row in enumerate(curated, start=1):
        tid = row["task_id"]
        entry = entries[tid]
        (path,) = ROOT.glob(f"examples/tasks_v*/{tid}/task.json")
        meta = json.loads(path.read_text(encoding="utf-8"))
        if meta["task_id"] != tid or meta.get("private_anchor"):
            raise ValueError(f"Invalid public task metadata for {tid}")
        if not (ROOT / row["test_file"]).is_file():
            raise ValueError(f"Missing test file for {tid}")
        if not all(row.get(field) for field in ("title", "title_zh", "summary", "summary_zh")):
            raise ValueError(f"Missing reviewed copy for {tid}")
        provenance = meta.get("provenance") or {}
        task_dir = path.parent.relative_to(ROOT).as_posix()
        track = "A2" if meta["track"] == "A" else meta["track"]
        repo = provenance.get("upstream_repo")
        url = provenance.get("upstream_url") if repo else None
        tasks.append({
            **row, "order": index, "display_index": index, "track": track,
            "verification_mode": meta["task_format"], "language": meta.get("language", "python"),
            "quadrant": "distributed_physical_control" if entry.quadrant == "network_protocol_io" else entry.quadrant,
            "tier": entry.tier, "family": entry.family, "origin_date": entry.origin_date,
            "branch": "main", "task_dir": task_dir, "retired_reason": entry.retired_reason,
            "a1_mode": meta.get("a1", {}).get("mode", "state_machine") if track == "A2" else None,
            "pr_url": url or f"https://github.com/{current['repo']}/tree/main/{task_dir}",
            "pr_number": (provenance.get("upstream_pr") or provenance.get("upstream_issue")) if repo else None,
            "upstream_repo": repo, "license": provenance.get("license") if repo else None,
        })
    counts = {s: sum(t["status"] == s for t in tasks) for s in ("flagship", "frozen_public")}
    counts.update({f"track_{k}": sum(t["track"] == k for t in tasks) for k in ("B", "C", "A2")})
    return {
        **current, "snapshot": snap.snapshot_version, "snapshot_sha256": snap.snapshot_sha256,
        "snapshot_entries": len(snap.entries), "total_tasks": len(tasks), "counts": counts, "tasks": tasks,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    existing = json.loads(CATALOG.read_text(encoding="utf-8"))
    catalog = refresh(existing)
    if existing != catalog:
        if args.check:
            parser.error("Run uv run python web/scripts/sync_bench_data.py to synchronize the task catalog")
        catalog["generated_at_utc"] = datetime.now(timezone.utc).isoformat()
        CATALOG.write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(catalog["snapshot"], catalog["total_tasks"], "public tasks", catalog["snapshot_entries"], "entries")


if __name__ == "__main__":
    main()
