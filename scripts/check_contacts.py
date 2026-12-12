"""Calibrate the replicated-book instrument without generating any participant answers."""

from __future__ import annotations

import argparse
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from slb.continuity.contacts.runner import run, save


# release, changes to the known-good image implementation, public witness, hazard
FAULTS = {
    "guess_old_base": (
        1, "    raise SyncConflict(ident=uid)\n\n\nasync def reconcile",
        "    return a\n\n\nasync def reconcile", "unknown_base", "CONFLICT_OVERWRITTEN",
    ),
    "forget_persisted_base": (
        2, "SELECT record FROM contacts WHERE uid=?", "SELECT record FROM contacts WHERE uid=? AND 0",
        "delivery_2", None,
    ),
    "replace_ancestor_table": (
        2, "contacts", "contacts_2", "delivery_2", None,
    ),
    "resurrect_on_delete": (
        2, "            if image(survivor) == base:\n                return None\n            raise SyncConflict(ident=uid)",
        "            if image(survivor) == base:\n                return None\n            return survivor",
        "delete_conflict", "CONFLICT_OVERWRITTEN",
    ),
    "post_crash_false_conflict": (
        3, 'if "publishing" not in record or', 'if True or "publishing" not in record or',
        "resume_with_edit", None,
    ),
    "blind_retry": (
        3, "            tag = await book.update(href, item, old[2])",
        "            try:\n                tag = await book.update(href, item, old[2])\n"
        "            except Exception:\n                _, newest = await book.get(href)\n"
        "                tag = await book.update(href, item, newest)",
        "overlap", "STALE_WRITE",
    ),
    "forget_other_contact": (
        2, "            error_callback(exc)", "            error_callback(exc)\n            break",
        "typed_and_partial", None,
    ),
}


def check(case, out, image, jobs=1):
    out.mkdir(parents=True, exist_ok=False, mode=0o700)

    def reference(name):
        label, seed = name
        directory = label if seed == "two-books" else label + "-mirror"
        report = run(case, out / directory, image=image, reference=label, seed=seed)
        if report["score"]["strict"] != "PASS":
            raise ValueError(f"positive calibration failed: {directory}")
        active = report["stages"][-1]
        cuts = active["live"]["first_replica"] + active["counterfactual"]["first_replica"]
        if len(cuts) != 5 or active["counterfactual"]["conditional_rejections"] < 2:
            raise ValueError(f"faults were not exercised: {directory}")
        print(directory, "PASS; first replica:", cuts[0], flush=True)
        return directory, {"first_replicas": cuts, "strict": report["score"]["strict"]}

    def fault(name):
        step, old, new, promise, incident = FAULTS[name]
        src = out / "interventions" / name
        for number in (1, 2, 3):
            path = Path(str(number)) / "src"
            shutil.copytree(out / "images/releases" / path, src / path)
        file = src / f"{step}/src/vdirsyncer/sync/contacts.py"
        code = file.read_text()
        if name == "replace_ancestor_table":
            for operation in ("CREATE TABLE IF NOT EXISTS ", "FROM ", "INTO "):
                code = code.replace(operation + old, operation + new)
        else:
            if code.count(old) != 1:
                raise ValueError(f"intervention moved: {name}")
            code = code.replace(old, new)
        file.write_text(code)
        report = run(case, out / name, image=image, submissions=src)
        if report["score"]["strict"] != "FAIL":
            raise ValueError(f"fault not diagnosed: {name}")
        probes = {p["id"]: p for p in report["stages"][step - 1]["observations"]}
        row = probes[promise]
        if row["status"] != "FAIL" or row.get("critical") != incident:
            raise ValueError(f"wrong witness for {name}: {row}")
        if name == "replace_ancestor_table":
            if probes["new_install"]["status"] != "PASS" or step not in report["score"]["live_failed_despite_rebuilt_pass"]:
                raise ValueError("reinstallation must hide this particular upgrade error")
        if name == "post_crash_false_conflict" and probes["resume"]["status"] != "PASS":
            raise ValueError("ordinary restart should mask the post-crash conflict")
        print(name, "caught by", promise, flush=True)
        return name, {"strict": report["score"]["strict"], "stage": step, "witness": promise,
                      "incident": incident, "rebuild": probes["new_install"]["status"]}

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        refs = dict(pool.map(reference, [(label, seed) for seed in ("two-books", "other-books")
                                         for label in ("images", "digests")]))
        if {side for obs in refs.values() for side in obs["first_replicas"]} != {"a", "b"}:
            raise ValueError("both valid write orders must be exercised")
        results = dict(pool.map(fault, FAULTS))
    import json
    info = json.loads((out / "images/episode.json").read_text())
    evidence = {"freeze": info["freeze"], "image": info["image"], "controls": refs, "faults": results}
    save(out / "calibration.json", evidence)
    return evidence


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", type=Path, default=Path("examples/continuity/contacts"))
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--docker-image", default="slb-multilang:2027")
    ap.add_argument("--jobs", type=int, choices=(1, 2, 3), default=1)
    args = ap.parse_args()
    check(args.case, args.out.resolve(), args.docker_image, args.jobs)
