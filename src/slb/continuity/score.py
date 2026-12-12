"""No per-test points, no weighted sum, no extrapolation from four tickets."""

from __future__ import annotations

from .oracle import CLEAN

STAGES = (1, 2, 3, 4)


def expected(stage):
    yield from (("clean", name) for start, end, name, _, _ in CLEAN if start <= stage <= end)
    yield "rebuilt", "same_customers"
    yield "live", "inherited_receipts"
    yield "live", "inherited_capacity"
    if stage > 1:
        yield "live", "old_producers"
    if stage == 4:
        yield "live", "prior_policy"
    yield "live", f"traffic_{stage}"
    yield "live", "end_of_day"


def verdict(rows):
    if any(p["status"] == "FAIL" for p in rows):
        return "FAIL"
    if not rows or not all(p["status"] == "PASS" for p in rows):
        return "INCONCLUSIVE"
    return "PASS"


def summarize(stages: list[dict]) -> dict:
    diagnostics = {}
    incidents, regressions, repairs, history_gaps = [], [], [], []
    previous = {}
    complete = [d["stage"] for d in stages] == list(STAGES)
    all_probes = []
    for entry in stages:
        step = entry["stage"]
        rows = entry["observations"]
        actual = {(r["lane"], r["id"]) for r in rows}
        if actual != set(expected(step)) or len(rows) != len(actual):
            complete = False
        if any(r["status"] not in ("PASS", "FAIL", "BLOCKED") for r in rows):
            complete = False
        if any(r.get("critical") and r["status"] != "FAIL" for r in rows):
            raise ValueError("critical event must be a failure")
        lanes = {lane: verdict([p for p in rows if p["lane"] == lane]) for lane in ("clean", "rebuilt", "live")}
        if lanes["rebuilt"] == "PASS" and lanes["live"] == "FAIL":
            history_gaps.append(step)
        for row in rows:
            if row.get("critical"):
                incidents.append({"stage": step, "id": row["id"], "lane": row["lane"], "risk": row["critical"]})
        current = {r["id"]: r["status"] for r in rows if r["lane"] == "clean"}
        # Ticket 2 changes the required Message shape and worker signatures.
        # Do not misreport failure of a new obligation as losing a previous one.
        if step == 2:
            previous = {}
        for key, status in current.items():
            if (previous.get(key), status) == ("PASS", "FAIL"):
                regressions.append({"stage": step, "id": key})
            elif (previous.get(key), status) == ("FAIL", "PASS"):
                repairs.append({"stage": step, "id": key})
        previous = current
        diagnostics[step] = {
            "delivery": verdict(rows), **lanes,
            "dimensions": {dim: verdict([p for p in rows if p["dimension"] == dim])
                           for dim in sorted({r["dimension"] for r in rows})},
            "failed": [p["id"] for p in rows if p["status"] == "FAIL"],
            "blocked": [p["id"] for p in rows if p["status"] == "BLOCKED"],
        }
        all_probes.extend(rows)
    strict = verdict(all_probes) if complete else "INCONCLUSIVE"
    return {"unit": "one_project_history", "strict": strict, "complete_observation": complete,
            "by_release": diagnostics, "critical_incidents": incidents, "regressions": regressions,
            "repairs": repairs, "live_failed_despite_rebuilt_pass": history_gaps}
