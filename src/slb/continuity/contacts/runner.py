"""Replicated address books: sealed observer, staged deployment and outcome histories."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from ..client import wire_hash
from ..oracle import Breach
from ..runner import IGNORED, generate, reveal, save, sha, snapshot
from ..score import verdict
from ..transport import Unobserved, image_id
from .observer import Customers
from .world import World

STAGES = (1, 2, 3)


def manifest(case):
    here = Path(__file__).resolve().parent
    files = {f"observer/{name}": sha(here / name)
             for name in ("rpc.py", "world.py", "observer.py", "runner.py")}
    for name in ("client.py", "runner.py", "score.py", "oracle.py", "transport.py"):
        files["shared/" + name] = sha(here.parent / name)
    for name in ("base/**/*", "requests/*.md", "BRIEF.md", "protocol.json", "reference/*/*.patch"):
        for entry in case.glob(name):
            if entry.is_symlink():
                raise ValueError("non-regular file in contract")
            if entry.is_file() and not IGNORED("", entry.relative_to(case).parts):
                files[entry.relative_to(case).as_posix()] = sha(entry)
    return {"sha256": hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(), "files": files}


def freeze_id(case):
    actual = manifest(case)
    if json.loads((case / "freeze.json").read_text()) != actual:
        raise ValueError("changed contact history or observer")
    return actual["sha256"]


def roster(stage):
    yield "live", "unknown_base"
    yield "live", f"delivery_{stage}"
    yield "rebuilt", "new_install"
    for name in ("legacy_modes", "empty_guard", "field_merge", "edit_wins" if stage == 1 else "delete_conflict"):
        yield "clean", name
    if stage >= 2:
        yield "clean", "typed_and_partial"
    if stage == 3:
        for name in ("resume", "resume_with_edit", "resume_with_conflict", "overlap", "overlap_conflict"):
            yield "clean", name


def summarize(stages):
    releases = {}
    complete = [s["stage"] for s in stages] == list(STAGES)
    previous = {}
    regressions, repairs, incidents, gaps = [], [], [], []
    all_observations = []
    for item in stages:
        step, rows = item["stage"], item["observations"]
        if sorted((p["lane"], p["id"]) for p in rows) != sorted(roster(step)):
            complete = False
        current = {}
        for p in rows:
            name = p["id"]
            if p["status"] not in ("PASS", "FAIL", "BLOCKED"):
                complete = False
            if p.get("critical"):
                if p["status"] != "FAIL":
                    raise ValueError("inconsistent harm marker")
                incidents.append({"stage": step, "id": name, "lane": p["lane"], "risk": p["critical"]})
            if p["lane"] != "clean":
                continue
            current[name] = p["status"]
            if (previous.get(name), p["status"]) == ("PASS", "FAIL"):
                regressions.append({"stage": step, "id": name})
            if (previous.get(name), p["status"]) == ("FAIL", "PASS"):
                repairs.append({"stage": step, "id": name})
        previous = current
        lanes = {k: verdict([p for p in rows if p["lane"] == k]) for k in ("clean", "live", "rebuilt")}
        if lanes["live"] == "FAIL" and lanes["rebuilt"] == "PASS":
            gaps.append(step)
        releases[step] = {
            **lanes, "delivery": verdict(rows),
            "dimensions": {key: verdict([p for p in rows if p["dimension"] == key])
                           for key in sorted({p["dimension"] for p in rows})},
            "failed": [p["id"] for p in rows if p["status"] == "FAIL"],
            "blocked": [p["id"] for p in rows if p["status"] == "BLOCKED"],
        }
        all_observations.extend(rows)
    return {"unit": "one_project_history", "complete_observation": complete,
            "strict": verdict(all_observations) if complete else "INCONCLUSIVE", "by_release": releases,
            "regressions": regressions, "repairs": repairs, "critical_incidents": incidents,
            "live_failed_despite_rebuilt_pass": gaps}


def counts(events):
    """Record whether the experiment really reached the cuts; a conflict isn't itself harm."""
    flips, deaths, rejected = [], 0, 0
    previous = None
    for event in events:
        if event["actor"] == "engine":
            rejected += event["response"].get("error") == "WrongEtagError"
            previous = event
        if event.get("result", {}).get("end", {}).get("kind") == "killed":
            if not previous or previous["request"][2] != "update" or "value" not in previous["response"]:
                raise Unobserved("no prior acknowledged storage action")
            flips.append(previous["request"][1])
            deaths += 1
            previous = None
    return {"killed_after_write": deaths, "first_replica": flips, "conditional_rejections": rejected}


def observe(base, package, state, out, stage, seed, image, *, live, valid):
    out.mkdir()
    state.mkdir(parents=True, exist_ok=True)
    before = wire_hash(state)
    with World(base, package, state, out, image) as world:
        observer = Customers(world, stage, seed)
        try:
            if not stage:
                observer.seed()
            elif live:
                valid = observer.live(valid)
            else:
                observer.clean()
        finally:
            save(out / "trace.json", world.events)
    details = {"before": before, "after": wire_hash(state), "replica": world.peer.version,
               "engine": world.engine.version, "trace_sha256": sha(out / "trace.json"),
               **counts(world.events)}
    return details, observer.probes, valid


def run(case, out, *, reference=None, submissions=None, command=None, image="slb-multilang:2027",
        seed=None, adapter_id=None):
    case, out = case.resolve(), out.resolve()
    if case.is_relative_to(out) or out.is_relative_to(case):
        raise ValueError("do not mix grading artifacts with the paper")
    if sum(x is not None for x in (reference, submissions, command)) != 1:
        raise ValueError("select one generation or replay mode")
    if reference is not None and reference not in {"images", "digests"}:
        raise ValueError("use a contacts calibration reference")
    if command is not None and (not isinstance(command, list) or not command or
                                any(not isinstance(entry, str) or not entry for entry in command)):
        raise ValueError("provide a trusted adapter argv list")
    protocol = json.loads((case / "protocol.json").read_text())
    if protocol["id"] != "contacts" or protocol["tickets"] != list(STAGES):
        raise ValueError("wrong case")
    lock = freeze_id(case)
    salt = seed or protocol["seed"]
    mode = "reference" if reference else "sequential" if command else "replay"
    report = {"experiment": "contacts", "freeze": lock, "mode": mode, "reference": reference,
              "seed": salt, "adapter_id": adapter_id, "official_eligible": False, "stages": []}
    out.mkdir(parents=True, exist_ok=False, mode=0o700)
    t0 = time.monotonic()
    tree = None
    try:
        ident = image_id(image)
        report["image"] = ident
        if mode != "replay":
            tree = Path(tempfile.mkdtemp(prefix="slb-contacts-")).resolve() / "project"
        state = out / "installation"
        zero = out / "releases/0"
        zero.mkdir(parents=True)
        base = zero / "src"
        parent = snapshot(case / "base/src", base)
        initial, _, valid = observe(base, base, state, zero / "live", 0, salt, ident, live=True, valid=True)
        report["initial"] = {"package_sha256": parent, **initial}
        prior = initial["after"]
        for step in STAGES:
            path = out / "releases" / str(step)
            path.mkdir()
            cost = None
            if tree is None:
                source = Path(submissions).resolve() / str(step) / "src"
            else:
                reveal(case, tree, step)
                source = tree / "src"
                with tempfile.TemporaryDirectory() as tmp:
                    if snapshot(source, Path(tmp).resolve() / "before") != parent:
                        raise Unobserved("inherited package differs from preceding release")
                if reference:
                    patch = case / "reference" / reference / f"{step}.patch"
                    subprocess.run(["git", "apply", "--whitespace=nowarn", str(patch)], check=True, cwd=tree)
                else:
                    cost = generate(command, tree, path, step, protocol)
            package = path / "src"
            digest = snapshot(source, package)
            if freeze_id(case) != lock or wire_hash(state) != prior:
                raise Unobserved("upstream, customer data or contract changed outside deployment")
            live, a, valid = observe(base, package, state, path / "live", step, salt, ident,
                                     live=True, valid=valid)
            other, b, _ = observe(base, package, path / "reconstructed", path / "counterfactual", step,
                                  salt, ident, live=False, valid=True)
            if (live["before"] != prior or live["engine"]["source"] != other["engine"]["source"]
                    or live["replica"]["source"] != other["replica"]["source"]
                    or live["replica"]["source"] != initial["replica"]["source"]):
                raise Unobserved("paired inputs changed")
            report["stages"].append({"stage": step, "parent_sha256": parent, "package_sha256": digest,
                                     "generation": cost, "live": live, "counterfactual": other,
                                     "observations": a + b})
            report["score"] = summarize(report["stages"])
            save(out / "episode.json", report)
            prior, parent = live["after"], digest
        if freeze_id(case) != lock:
            raise Unobserved("examiner changed during the trial")
    except (Breach, Unobserved, OSError, ValueError, subprocess.SubprocessError) as exc:
        report["interruption"] = f"{type(exc).__name__}: {exc}"
    finally:
        if tree:
            shutil.move(str(tree.parent), str(out / "work"))
        report["wall_seconds"] = round(time.monotonic() - t0, 3)
        report["score"] = summarize(report["stages"])
        if "interruption" in report:
            report["score"]["strict"] = "INCONCLUSIVE"
        save(out / "episode.json", report)
    return report
