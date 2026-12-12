"""Offline falsification tests. Change a reference, never a contestant or the grading rules."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from slb.continuity.runner import run, save

# name -> (release, single deliberate change, required witness, expected incident or None)
FAULTS = {
    "drop_in_flight": (
        2, 'self.conn.execute("ALTER TABLE Queue ADD COLUMN claim_id INTEGER NOT NULL DEFAULT 0")',
        'self.conn.execute("ALTER TABLE Queue ADD COLUMN claim_id INTEGER NOT NULL DEFAULT 0")\n'
        '                self.conn.execute("DELETE FROM Queue WHERE status=1")',
        "inherited_receipts", "MISSING_ORDER",
    ),
    "forget_old_keys": (
        2, 'self.conn.execute("ALTER TABLE Queue ADD COLUMN claim_id INTEGER NOT NULL DEFAULT 0")',
        'self.conn.execute("ALTER TABLE Queue ADD COLUMN claim_id INTEGER NOT NULL DEFAULT 0")\n'
        '                self.conn.execute("UPDATE Queue SET idempotency_key=NULL")',
        "inherited_receipts", "RECEIPT_CHANGED",
    ),
    "stale_worker": (
        3, "AND claim_id=? AND", "AND ? IS NOT NULL AND", "delayed_worker", "STALE_ACCEPTED",
    ),
    "double_settle": (
        2, "AND (status=1 OR (status=3 AND ?=0))",
        "AND (status IN (0,1,2) OR (status=3 AND ?=0))", "competing_workers", "DOUBLE_SETTLEMENT",
    ),
    "replay_at_capacity": (
        3, "key = idempotency_key\n", "key = idempotency_key\n"
        '            if self.full(): raise sqlite3.IntegrityError("backlog")\n',
        "full_queue", None,
    ),
    "dirty_read": (
        1, 'self.conn.execute("RELEASE operation")',
        'self.conn.execute("RELEASE operation")\n                self.conn.commit()',
        "producer_crash", "DIRTY_READ",
    ),
    "half_handoff": (
        3, 'self.conn.execute("ROLLBACK TO operation")',
        "pass  # forgotten savepoint rollback", "handoff_rejection", "RECEIPT_CHANGED",
    ),
    "pruned_retry": (
        4, "AFTER DELETE ON Queue WHEN OLD.idempotency_key IS NOT NULL",
        "AFTER DELETE ON Queue WHEN OLD.status=3 AND OLD.idempotency_key IS NOT NULL",
        "retired_receipt", "RESURRECTION",
    ),
    "late_release": (
        4, "DELETE FROM Retired WHERE k=? AND id=?", "DELETE FROM Retired WHERE k=? AND ? IS NOT NULL",
        "retired_receipt", None,
    ),
}


def signature(report):
    return [[(p["lane"], p["id"], p["status"], p.get("critical")) for p in s["observations"]]
            for s in report["stages"]]


def verify(case, out, image, faults):
    out.mkdir(parents=True, exist_ok=False, mode=0o700)
    results = {}
    for ref in ("columns", "ledger"):
        report = run(case, out / ref, reference=ref, image=image)
        if report["score"]["strict"] != "PASS":
            raise ValueError(f"{ref} positive control failed (see {out/ref})")
        replay = run(case, out / f"{ref}-again", submissions=out / ref / "releases",
                     image=image, seed="museum-海报-2")
        if signature(report) != signature(replay) or replay["score"]["strict"] != "PASS":
            raise ValueError(f"unstable reference: {ref}")
        results[ref] = {"strict": report["score"]["strict"], "other_seed": replay["score"]["strict"]}
        print(ref, "PASS: original and renamed workload", flush=True)
    findings = {}
    for name in faults:
        stage, old, new, promise, incident = FAULTS[name]
        src = out / "injections" / name
        for version in range(1, 5):
            part = Path(str(version)) / "src"
            shutil.copytree(out / "columns/releases" / part, src / part)
        entry = src / str(stage) / "src/litequeue/__init__.py"
        raw = entry.read_text()
        if raw.count(old) != 1:
            raise ValueError(f"fault location changed: {name}")
        entry.write_text(raw.replace(old, new))
        report = run(case, out / name, submissions=src, image=image)
        score = report["score"]
        if score["strict"] != "FAIL" or len(report["stages"]) != 4:
            raise ValueError(f"expected a complete negative observation: {name}")
        observation = next(p for p in report["stages"][stage-1]["observations"] if p["id"] == promise)
        if observation["status"] != "FAIL" or observation.get("critical") != incident:
            raise ValueError(f"wrong causal witness for {name}: {observation}")
        if name in ("drop_in_flight", "forget_old_keys"):
            if stage not in score["live_failed_despite_rebuilt_pass"] or score["by_release"][stage]["clean"] != "PASS":
                raise ValueError("expected migration-only harm masked by both reset controls")
        if name == "replay_at_capacity":
            if ({"stage": 3, "id": promise} not in score["regressions"]
                    or {"stage": 4, "id": promise} not in score["repairs"]
                    or score["by_release"][4]["delivery"] != "PASS"):
                raise ValueError("expected a repaired regression without restoring strict credit")
        findings[name] = {"stage": stage, "witness": promise, "incident": incident, "strict": score["strict"],
                          "final": score["by_release"][4]["delivery"],
                          "rebuilt": score["by_release"][stage]["rebuilt"],
                          "clean": score["by_release"][stage]["clean"],
                          "live": score["by_release"][stage]["live"]}
        print(name, "caught by", promise, flush=True)
    summary = {"freeze": report["freeze"], "image": report["image"], "controls": results, "injections": findings}
    save(out / "calibration.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", type=Path, default=Path("examples/continuity/litequeue"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--docker-image", default="slb-multilang:2027")
    parser.add_argument("--faults", nargs="+", choices=sorted(FAULTS))
    args = parser.parse_args()
    verify(args.case, args.out.resolve(), args.docker_image, args.faults or list(FAULTS))
