"""Rebuild the two public, sequential delivery chains and re-exercise their customer histories."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

from slb.continuity.runner import IGNORED, freeze_id, run, save, sha
from slb.snapshot import compute_submission_sha256
from verify_continuity import need, verify


def materialize(case, patches, dest, record):
    """Apply release N only to release N-1. Check the exact deployed source at every boundary."""
    archived = None
    for version, expected in enumerate(record["packages"], 1):
        root = dest / str(version)
        patch = patches / f"{version}.patch"
        need(sha(patch) == expected["patch_sha256"], "distribution patch changed")
        shutil.copytree(archived or case / "base/src", root / "src", ignore=IGNORED)
        subprocess.run(["git", "apply", "--whitespace=nowarn", str(patch.resolve())], cwd=root, check=True,
                       env={**os.environ, "GIT_CEILING_DIRECTORIES": str(root.parent)})
        archived = root / "src"
        for path in [archived, *archived.rglob("*")]:
            path.chmod(0o755 if path.is_dir() else 0o644)
        need(compute_submission_sha256(archived) == expected["sha256"], f"release {version} source mismatch")


def exercise(root, out, image, labels):
    case = root / "examples/continuity/litequeue"
    stored = json.loads((root / "docs/continuity/observations.json").read_text())
    need(stored["episode_sha256"] == freeze_id(case), "wrong paper or examiner")
    out.mkdir(parents=True, exist_ok=False, mode=0o700)
    comparisons = {}
    for name in labels:
        expected = stored["deliveries"][name]
        archive = out / "packages" / name
        materialize(case, root / "examples/continuity/answers/litequeue" / name, archive, expected)
        report = run(case, out / name, submissions=archive, image=image)
        verified = verify(case, out / name)
        observed = [[s["stage"], p["lane"], p["id"], p["status"], p.get("critical")]
                    for s in report["stages"] for p in s["observations"]]
        need(verified["verdict"] == expected["strict"], f"{name}: strict result changed")
        need(observed == expected["observations"], f"{name}: diagnostic disagreement")
        comparisons[name] = {k: v for k, v in verified.items() if k != "behavior"}
        print(name, "matches all recorded outcomes;", verified["observed_overlap"], "of", verified["races"],
              "races overlapped;", verified["confirmed_process_deaths"], "confirmed process deaths", flush=True)
    save(out / "reproduction.json", comparisons)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path, help="New archive directory")
    parser.add_argument("--docker-image", default="slb-multilang:2027")
    parser.add_argument("--configuration", choices=["astra", "step"], action="append")
    args = parser.parse_args()
    exercise(Path(__file__).resolve().parents[1], args.out.resolve(), args.docker_image,
             args.configuration or ("astra", "step"))
