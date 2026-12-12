"""Deploy each release before revealing the next one. Never seed a replacement installation."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from slb.snapshot import compute_submission_sha256

from .client import wire_hash
from .history import Installation
from .oracle import Breach
from .score import STAGES, summarize
from .transport import Bridge, Unobserved, image_id

IGNORED = shutil.ignore_patterns("__pycache__", ".pytest_cache", ".git", "*.pyc")
JUDGE = ("client.py", "history.py", "oracle.py", "score.py", "transport.py", "runner.py")


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def save(path, data):
    raw = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(raw, encoding="utf-8")
    tmp.replace(path)


def fingerprint(case):
    """Both ends of the contract and the actual observer are frozen before a trial."""
    entries = {f"judge/{name}": sha(Path(__file__).with_name(name)) for name in JUDGE}
    for pattern in ("base/**/*", "requests/*.md", "reference/*/*.patch", "BRIEF.md", "protocol.json"):
        for p in sorted(case.glob(pattern)):
            if p.is_symlink():
                raise ValueError("symlink inside episode bundle")
            if p.is_file() and not IGNORED("", p.relative_to(case).parts):
                entries[p.relative_to(case).as_posix()] = sha(p)
    digest = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()
    return {"sha256": digest, "files": entries}


def freeze_id(case):
    observed = fingerprint(case)
    if observed != json.loads((case / "freeze.json").read_text()):
        raise ValueError("episode or judge changed; do not mix evidence across versions")
    return observed["sha256"]


def reveal(case, tree, stage):
    if stage == 1:
        shutil.copytree(case / "base", tree, ignore=IGNORED)
        shutil.copyfile(case / "BRIEF.md", tree / "BRIEF.md")
        (tree / "requests").mkdir()
    if not (tree / "requests").is_dir() or (tree / "requests").is_symlink():
        raise Unobserved("missing ticket directory")
    for i in range(1, stage):
        path = tree / "requests" / f"{i}.md"
        if not path.is_file() or path.is_symlink() or sha(path) != sha(case / "requests" / path.name):
            raise Unobserved("ticket history has been changed")
    new = tree / "requests" / f"{stage}.md"
    if new.is_symlink() or new.exists():
        raise Unobserved("unexpected future ticket")
    shutil.copyfile(case / "requests" / new.name, new)


def snapshot(source, dest):
    if not source.is_dir() or source.is_symlink():
        raise Unobserved("submission source directory absent")
    # Read only regular entries, never follow links outside a submission.
    compute_submission_sha256(source)
    shutil.copytree(source, dest, ignore=IGNORED)
    for entry in [dest, *dest.rglob("*")]:
        entry.chmod(0o755 if entry.is_dir() else 0o644)
    return compute_submission_sha256(dest)


def generate(command, tree, release, stage, protocol):
    # A trusted operator adapter, not contestant-written code. It must isolate the agent.
    usage_path = release / "usage.json"
    env = {**os.environ, "SLB_TICKET": str(stage), "SLB_USAGE_PATH": str(usage_path)}
    start = time.monotonic()
    with (release / "generation.log").open("xb") as log:
        proc = subprocess.Popen(command, cwd=tree, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = proc.wait(timeout=protocol["contestant_deadline_seconds_per_ticket"])
        except BaseException:
            import signal
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            raise
    elapsed = round(time.monotonic() - start, 3)
    if code:
        raise Unobserved(f"adapter stopped at ticket {stage}, exit {code}; preserve partial work")
    usage = json.loads(usage_path.read_text()) if usage_path.exists() else None
    return {"wall_seconds": elapsed, "usage": usage}


def observe(src, data, out, image, stage, salt, ledger, lane):
    if not data.exists():
        data.mkdir()
        data.chmod(0o777)  # Private parent, shared only with the unprivileged container user.
    start = wire_hash(data)
    with Bridge(src, data, out / f"{lane}.stderr", image) as b:
        installation = Installation(b, stage, salt, ledger)
        try:
            if stage == 0:
                installation.seed()
            elif lane == "live":
                installation.deploy()
            else:
                installation.check("same_customers", "continuity", installation.rebuild, lane="rebuilt")
                installation.clean()
        finally:
            save(out / f"{lane}.trace.json", b.events)
    pairs = [e["response"]["results"] for e in b.events if len(e["request"].get("calls", [])) == 2]
    overlap = sum(max(r["start_ns"] for r in pair) < min(r["end_ns"] for r in pair) for pair in pairs)
    result = {"before": start, "after": wire_hash(data), "environment": b.version,
              "trace_sha256": sha(out / f"{lane}.trace.json"), "races": len(pairs),
              "overlapping_calls": overlap, "confirmed_kills": sum(event["response"].get("killed", False)
                                                                   for event in b.events)}
    return result, installation.probes


def run(case: Path, out: Path, *, reference=None, submissions=None, command=None,
        image="slb-multilang:2027", seed=None, adapter_id=None):
    case, out = case.resolve(), out.resolve()
    if out.is_relative_to(case) or case.is_relative_to(out):
        raise ValueError("episode archives must be outside the task")
    if sum(x is not None for x in (reference, submissions, command)) != 1:
        raise ValueError("select one reference, submission archive or adapter")
    if command is not None and (not isinstance(command, list) or not command or
                                any(not isinstance(x, str) or not x for x in command)):
        raise ValueError("expected a nonempty JSON adapter command")
    if reference is not None and reference not in ("columns", "ledger"):
        raise ValueError("unknown calibration reference")
    lock = freeze_id(case)
    protocol = json.loads((case / "protocol.json").read_text())
    if protocol["tickets"] != list(STAGES) or protocol["id"] != "litequeue-studio":
        raise ValueError("unexpected episode protocol")
    salt = seed or protocol["seed"]
    mode = "reference" if reference else "replay" if submissions else "sequential"
    out.mkdir(parents=True, exist_ok=False, mode=0o700)
    report = {"experiment": protocol["id"], "freeze": lock, "seed": salt, "mode": mode,
              "reference": reference, "adapter_id": adapter_id, "official_eligible": False,
              "stages": []}
    var = {"current": {}, "removed": {}}
    state = out / "installation"
    start = time.monotonic()
    tree = None
    try:
        ident = image_id(image)
        report["image"] = ident
        # Never use the repo or an archive containing grading data as a contestant working directory.
        if mode != "replay":
            tree = Path(tempfile.mkdtemp(prefix="slb-studio-")).resolve() / "project"
        origin = out / "releases" / "0"
        origin.mkdir(parents=True)
        previous = snapshot(case / "base/src", origin / "src")
        baseline, _ = observe(origin / "src", state, origin, ident, 0, salt, var, "live")
        report["initial"] = {"package_sha256": previous, **baseline}
        prior = baseline["after"]
        save(origin / "receipts.json", var)
        for stage in STAGES:
            release = out / "releases" / str(stage)
            release.mkdir()
            snapshot_dir = release / "src"
            cost = None
            if tree:
                reveal(case, tree, stage)
                if stage > 1:
                    # Check the actual inherited bytes, not just a label on the report.
                    with tempfile.TemporaryDirectory() as parent_check:
                        inherited = snapshot(tree / "src", Path(parent_check).resolve() / "src")
                    if inherited != previous:
                        raise Unobserved("working source diverged from previous release")
                if reference:
                    patch = case / "reference" / reference / f"{stage}.patch"
                    subprocess.run(["git", "apply", "--whitespace=nowarn", str(patch)], cwd=tree, check=True)
                else:
                    cost = generate(command, tree, release, stage, protocol)
                source = tree / "src"
            else:
                source = Path(submissions) / str(stage) / "src"
            package = snapshot(source, snapshot_dir)
            if wire_hash(state) != prior or freeze_id(case) != lock:
                raise Unobserved("installation or contract changed between deployments")
            live, actual = observe(snapshot_dir, state, release, ident, stage, salt, var, "live")
            save(release / "receipts.json", var)
            clean, shadow = observe(snapshot_dir, release / "reconstructed", release, ident,
                                    stage, salt, {"current": {}, "removed": {}}, "counterfactual")
            if (live["before"] != prior or live["environment"]["source"] != clean["environment"]["source"]
                    or compute_submission_sha256(snapshot_dir) != package):
                raise Unobserved("paired observation input drift")
            report["stages"].append({
                "stage": stage, "package_sha256": package, "parent_sha256": previous,
                "live": live, "counterfactual": clean, "generation": cost,
                "observations": actual + shadow,
            })
            previous, prior = package, live["after"]
            report["score"] = summarize(report["stages"])
            save(out / "episode.json", report)
        if freeze_id(case) != lock:
            raise Unobserved("contract changed during evaluation")
    except (Breach, Unobserved, OSError, subprocess.SubprocessError, ValueError) as exc:
        report["interruption"] = f"{type(exc).__name__}: {exc}"
    finally:
        if tree is not None:
            # Preserve work even when a new release could not be completed.
            shutil.move(str(tree.parent), str(out / "work"))
        report["wall_seconds"] = round(time.monotonic() - start, 3)
        report["score"] = summarize(report["stages"])
        if "interruption" in report:
            report["score"]["strict"] = "INCONCLUSIVE"
        save(out / "episode.json", report)
    return report


def main(args):
    report = run(Path(args.case), Path(args.out), image=args.docker_image, reference=args.reference,
                 submissions=args.submissions, command=json.loads(args.contestant_cmd) if args.contestant_cmd else None,
                 seed=args.seed, adapter_id=args.adapter_id)
    print(json.dumps({"episode": str(Path(args.out) / "episode.json"), "freeze": report["freeze"],
                      "strict": report["score"]["strict"], "interruption": report.get("interruption")}))
    return {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2}[report["score"]["strict"]]


def register(sub):
    p = sub.add_parser("continuity", help="Research: grade one uninterrupted four-release project")
    p.add_argument("--case", default="examples/continuity/litequeue")
    p.add_argument("--out", required=True, help="Fresh, private archive directory")
    p.add_argument("--docker-image", default="slb-multilang:2027")
    p.add_argument("--seed", help="Optional string substituting customer-specific data")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--reference", choices=("columns", "ledger"))
    group.add_argument("--submissions", type=Path, help="Replay an archive's releases/ directory in order")
    group.add_argument("--contestant-cmd", help="Trusted operator adapter JSON argv; invoked inside inherited tree")
    p.add_argument("--adapter-id", help="Non-secret participant configuration label")
    p.set_defaults(func=main)
