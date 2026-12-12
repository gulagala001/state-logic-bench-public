"""Unified CLI; each study keeps its own frozen contract and observer."""
from __future__ import annotations

import json
from pathlib import Path

from . import runner
from .contacts import runner as contacts


def main(args):
    case = Path(args.case)
    if json.loads((case / "protocol.json").read_text())["id"] == "litequeue-studio":
        return runner.main(args)
    result = contacts.run(case, Path(args.out), image=args.docker_image, seed=args.seed,
                          reference=args.reference, submissions=args.submissions, adapter_id=args.adapter_id,
                          command=json.loads(args.contestant_cmd) if args.contestant_cmd else None)
    print(json.dumps({"episode": str(Path(args.out) / "episode.json"), "freeze": result["freeze"],
                      "strict": result["score"]["strict"], "interruption": result.get("interruption")}))
    return {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2}[result["score"]["strict"]]


def register(sub):
    p = sub.add_parser("continuity", help="Research: one installed project across sequential releases")
    p.add_argument("--case", default="examples/continuity/litequeue",
                   help="Path to the litequeue or contacts case directory")
    p.add_argument("--out", required=True, help="Fresh private archive directory")
    p.add_argument("--docker-image", default="slb-multilang:2027")
    p.add_argument("--seed", help="Optional input variant (not a new project)")
    select = p.add_mutually_exclusive_group(required=True)
    select.add_argument("--reference", choices=("columns", "ledger", "images", "digests"))
    select.add_argument("--submissions", type=Path, help="Archive's releases/ directory")
    select.add_argument("--contestant-cmd", help="Trusted operator adapter JSON argv")
    p.add_argument("--adapter-id", help="Non-secret participant label")
    p.set_defaults(func=main)
