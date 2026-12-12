"""Recompute an episode from captured public calls; no model, Docker or candidate execution.

The archive is evidence, not a signature. Validate a separately supplied source replay
as well, comparing outcomes rather than clocks, winning worker IDs, or UUIDs.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from slb.continuity.client import wire_hash
from slb.continuity.history import Installation
from slb.continuity.runner import freeze_id, sha
from slb.continuity.score import STAGES, summarize
from slb.snapshot import compute_submission_sha256


def need(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def identical(a, b):
    return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(b, sort_keys=True, allow_nan=False)


class Tape:
    """A read-only transcript, with no access to the participant or expected implementation."""
    def __init__(self, records):
        self.records = records
        self.events = []
        self.pairs = self.overlaps = self.deaths = 0

    def advance(self, expected):
        at = len(self.events)
        need(at < len(self.records), f"missing call #{at}")
        row = self.records[at]
        need(identical(row["request"], expected), f"action drift at #{at}")
        self.events.append(row)
        return row["response"]

    def invoke(self, *calls):
        results = self.advance({"calls": calls})["results"]
        need(len(calls) == len(results), "partial action response")
        for r in results:
            need(("value" in r) != ("error" in r), "missing/conflicting return")
            need(0 <= r["start_ns"] <= r["end_ns"], "invalid interval")
        if len(results) == 2:
            self.pairs += 1
            self.overlaps += max(r["start_ns"] for r in results) < min(r["end_ns"] for r in results)
        return results

    def kill(self, client="a"):
        need(self.advance({"kill": client}) == {"killed": True}, "unconfirmed interruption")
        self.deaths += 1

    def verify(self, meta):
        need(len(self.records) == len(self.events), "unexamined calls at end of trace")
        need((self.pairs, self.overlaps, self.deaths) ==
             (meta["races"], meta["overlapping_calls"], meta["confirmed_kills"]), "fault schedule drift")


def verify(case: Path, archive: Path):
    archive = archive.resolve()
    report = read(archive / "episode.json")
    need(report["freeze"] == freeze_id(case), "wrong trial/observer")
    need(not report.get("interruption"), "interrupted evidence must not be scored")
    need([s["stage"] for s in report["stages"]] == list(STAGES), "incomplete project")
    ledger = {"current": {}, "removed": {}}
    prev = before = None
    proof = []
    overlap = races = deaths = 0
    for step, release in enumerate([report["initial"], *report["stages"]]):
        package = archive / "releases" / str(step)
        src = package / "src"
        need(compute_submission_sha256(src) == release["package_sha256"], f"altered source at release {step}")
        if step:
            need(prev == release["parent_sha256"], "broken source chain")
            if report["mode"] == "sequential":
                cost = release["generation"]
                need(isinstance(cost["wall_seconds"], (int, float)) and cost["wall_seconds"] >= 0, "missing time")
                if cost["usage"] is not None:
                    need(identical(read(package / "usage.json"), cost["usage"]), "usage record changed")
        else:
            # Frozen upstream itself must have actually seeded the queue.
            from tempfile import TemporaryDirectory
            from slb.continuity.runner import snapshot
            with TemporaryDirectory() as tmp:
                baseline = snapshot(case / "base/src", Path(tmp).resolve() / "src")
            need(baseline == release["package_sha256"], "wrong seed producer")
        prev = release["package_sha256"]
        observed = []
        for lane in (("live", "counterfactual") if step else ("live",)):
            meta = release[lane] if step else release
            path = package / f"{lane}.trace.json"
            need(meta["trace_sha256"] == sha(path), "trace digest mismatch")
            need(meta["environment"]["source"] == wire_hash(src), "container saw different submission")
            need(meta["environment"]["installation"] == meta["before"], "container saw different installation")
            need(meta["environment"]["bridge"] == sha(Path(__file__).resolve().parents[1] /
                                                         "src/slb/continuity/client.py"), "different client")
            tape = Tape(read(path))
            state = ledger if lane == "live" else {"current": {}, "removed": {}}
            probe = Installation(tape, step, report["seed"], state)
            if lane == "live":
                if before is not None:
                    need(before == meta["before"], "installation reset between tickets")
                before = meta["after"]
                if step:
                    probe.deploy()
                else:
                    probe.seed()
                need(identical(ledger, read(package / "receipts.json")), "external receipt ledger drift")
            else:
                probe.check("same_customers", "continuity", probe.rebuild, lane="rebuilt")
                probe.clean()
            tape.verify(meta)
            races += tape.pairs
            overlap += tape.overlaps
            deaths += tape.deaths
            observed.extend(probe.probes)
        if step:
            need(identical(observed, release["observations"]), "observer findings differ from evidence")
            proof.append({"stage": step, "observations": observed})
    need(before == wire_hash(archive / "installation"), "final installation digest changed")
    score = summarize(proof)
    need(identical(score, report["score"]), "score inconsistent with receipts")
    need(score["strict"] in ("PASS", "FAIL"), "no conclusive strict result")
    return {"verdict": score["strict"], "races": races, "observed_overlap": overlap,
            "confirmed_process_deaths": deaths, "freeze": report["freeze"], "seed": report["seed"],
            "image": report["image"],
            "source_chain": [s["package_sha256"] for s in report["stages"]],
            "behavior": [[(p["lane"], p["id"], p["status"], p.get("critical"))
                          for p in s["observations"]] for s in proof]}


def paired(case, run, replay):
    a, b = verify(case, run), verify(case, replay)
    for field in ("freeze", "seed", "source_chain", "behavior", "verdict"):
        need(a[field] == b[field], f"replay mismatch: {field}")
    need(run.resolve() != replay.resolve(), "provide a separate replay directory")
    # Same bytes on disk are a copied archive, not fresh execution evidence.
    first = read(run / "episode.json")
    second = read(replay / "episode.json")
    need(first["initial"]["trace_sha256"] != second["initial"]["trace_sha256"], "identical seed trace")
    need(all(x[lane]["trace_sha256"] != y[lane]["trace_sha256"]
             for x, y in zip(first["stages"], second["stages"])
             for lane in ("live", "counterfactual")), "trace reused across runs")
    return a, b


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", type=Path, default=Path("examples/continuity/litequeue"))
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--replay", type=Path)
    args = parser.parse_args()
    results = paired(args.case, args.run, args.replay) if args.replay else [verify(args.case, args.run)]
    for result in results:
        print(json.dumps({k: v for k, v in result.items() if k not in ("behavior", "source_chain")}))
