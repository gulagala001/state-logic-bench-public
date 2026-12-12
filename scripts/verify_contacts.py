"""Replay customer intentions and independently reconstruct the replicas from acknowledged writes."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

from slb.continuity.client import wire_hash
from slb.continuity.contacts.observer import Customers
from slb.continuity.contacts.runner import STAGES, counts, freeze_id, summarize
from slb.continuity.runner import sha, snapshot
from slb.snapshot import compute_submission_sha256
from verify_continuity import identical, need, read


def account(books, event):
    """Do not trust either sync's success flag or a claimed final snapshot."""
    name, side, operation, args = event["request"]
    records = books.setdefault((name, side), {})
    receipt = event["response"]
    if "error" in receipt:
        if receipt["error"] == "WrongEtagError":
            need(operation in ("update", "delete") and args[0] in records
                 and records[args[0]][1] != args[-1], "spurious version rejection")
        elif receipt["error"] == "NotFoundError":
            need(args[0] not in records, "claimed missing file still exists")
        elif receipt["error"] == "AlreadyExistingError":
            need(operation == "upload", "unexpected duplicate response")
        else:
            raise ValueError("unknown storage result")
        return
    result = receipt["value"]
    if operation == "inspect":
        need(identical(result, records), "files disagree with previously acknowledged writes")
    elif operation == "list":
        need(sorted(result) == sorted([href, v[1]] for href, v in records.items()), "inconsistent directory")
    elif operation == "get":
        need(args[0] in records and result == records[args[0]], "read of a different file")
    elif operation == "upload":
        href, etag = result
        need(href not in records, "duplicate upload")
        records[href] = [args[0], etag]
    elif operation in ("update", "delete"):
        need(args[0] in records and records[args[0]][1] == args[-1], "storage accepted stale write")
        if operation == "delete":
            del records[args[0]]
        else:
            records[args[0]] = [args[1], result]
    else:
        raise ValueError("unknown storage operation")


class Tape:
    def __init__(self, rows, books):
        self.rows = rows
        self.books = books
        self.events = []

    def advance(self):
        need(len(self.events) < len(self.rows), "incomplete conversation")
        row = self.rows[len(self.events)]
        self.events.append(row)
        return row

    def remote(self, book, side, method, *args):
        event = self.advance()
        need(event["actor"] == "customer" and event["request"] == [book, side, method, list(args)],
             "different customer action")
        account(self.books, event)
        return event["response"]["value"]

    def sync(self, book, mode, callback=False, *, interrupt=False, interleave=None):
        event = self.advance()
        need(event == {"actor": "caller", "sync": {"book": book, "mode": mode, "callback": callback}},
             "unexpected sync invocation")
        hit = False
        while len(self.events) < len(self.rows):
            event = self.rows[len(self.events)]
            if event["actor"] == "customer":
                need(bool(interleave), "unrequested customer action during sync")
                next_call = next((r for r in self.rows[len(self.events):] if r["actor"] != "customer"), None)
                need(next_call and next_call["actor"] == "engine" and next_call["request"][2] == "update",
                     "race was not interposed on update")
                interleave(next_call["request"][1])
                interleave = None
                continue
            row = self.advance()
            if row["actor"] == "caller":
                result = row["result"]
                need(hit == (result["end"]["kind"] == "killed"), "inconsistent interruption report")
                return result
            need(not hit and row["actor"] == "engine" and row["request"][0] == book, "impossible operation")
            if row["request"][2] == "update":
                need(not interleave, "missing client edit before conditional update")
                hit = interrupt and "value" in row["response"]
            account(self.books, row)
        raise ValueError("engine outcome missing")


def verify(case, archive):
    root = archive.resolve()
    report = read(root / "episode.json")
    need(report["freeze"] == freeze_id(case), "different exam")
    need(not report.get("interruption"), "incomplete run")
    need([item["stage"] for item in report["stages"]] == list(STAGES), "missing releases")
    proof, books = [], {}
    parent = installed = None
    valid = True
    cuts, rejects = [], 0
    with tempfile.TemporaryDirectory() as d:
        base = Path(d).resolve() / "original"
        initial = snapshot(case / "base/src", base)
        server = wire_hash(base)
    for n, release in enumerate([report["initial"], *report["stages"]]):
        package = root / "releases" / str(n)
        src = package / "src"
        need(release["package_sha256"] == compute_submission_sha256(src), "different submission")
        if n == 0:
            need(release["package_sha256"] == initial, "different origin")
        else:
            need(release["parent_sha256"] == parent, "disconnected source chain")
            if report["mode"] == "sequential":
                cost = release["generation"]
                need(cost["wall_seconds"] >= 0, "invalid resource use")
                if cost["usage"] is not None:
                    need(identical(cost["usage"], read(package / "usage.json")), "usage changed")
        parent = release["package_sha256"]
        observations = []
        for lane in (("live", "counterfactual") if n else ("live",)):
            live = lane == "live"
            meta = release[lane] if n else release
            trace = package / lane / "trace.json"
            need(sha(trace) == meta["trace_sha256"], "trace digest mismatch")
            need(meta["replica"]["source"] == server and meta["engine"]["source"] == wire_hash(src),
                 "replica or engine changed")
            if live:
                if installed is not None:
                    need(meta["before"] == installed, "reset between tickets")
                installed = meta["after"]
            transcript = read(trace)
            tape = Tape(transcript, books if live else {})
            customer = Customers(tape, n, report["seed"])
            if n == 0:
                customer.seed()
            elif live:
                valid = customer.live(valid)
            else:
                customer.clean()
            need(len(tape.events) == len(transcript), "extra calls")
            for key, value in counts(transcript).items():
                need(meta[key] == value, "fault counts disagree")
            cuts.extend(meta["first_replica"])
            rejects += meta["conditional_rejections"]
            observations.extend(customer.probes)
        if n:
            need(identical(release["observations"], observations), "judgment drift")
            proof.append({"stage": n, "observations": observations})
    need(wire_hash(root / "installation") == installed, "last installation changed")
    score = summarize(proof)
    need(identical(score, report["score"]), "incorrect score")
    need(score["strict"] in ("PASS", "FAIL"), "no conclusive verdict")
    return {"verdict": score["strict"], "seed": report["seed"], "freeze": report["freeze"], "image": report["image"],
            "first_replicas": cuts, "stale_rejections": rejects,
            "source_chain": [s["package_sha256"] for s in report["stages"]],
            "behavior": [[s["stage"], p["lane"], p["id"], p["status"], p.get("critical")]
                         for s in proof for p in s["observations"]]}


def paired(case, first, other):
    a, b = verify(case, first), verify(case, other)
    for key in ("seed", "freeze", "behavior", "source_chain", "verdict"):
        need(a[key] == b[key], f"different {key}")
    first_report, second_report = read(first / "episode.json"), read(other / "episode.json")
    need(first_report["initial"]["trace_sha256"] != second_report["initial"]["trace_sha256"],
         "identical seed trace, not a new run")
    for left, right in zip(first_report["stages"], second_report["stages"]):
        for lane in ("live", "counterfactual"):
            need(left[lane]["trace_sha256"] != right[lane]["trace_sha256"], "copied evidence")
    return a, b


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", type=Path, default=Path("examples/continuity/contacts"))
    ap.add_argument("--run", type=Path, required=True)
    ap.add_argument("--replay", type=Path)
    args = ap.parse_args()
    checks = paired(args.case, args.run, args.replay) if args.replay else [verify(args.case, args.run)]
    for check in checks:
        print(json.dumps({key: v for key, v in check.items() if key not in ("source_chain", "behavior")}))
