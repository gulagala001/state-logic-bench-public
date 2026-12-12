"""One Codex CLI turn on an inherited workspace. Operator-side, not part of the paper.

Run through slb continuity --contestant-cmd. A provider wrapper must add auth
and --ignore-user-config/--ignore-rules; never put a credential in argv.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

CONFIGS = {
    "astra": ("openai", "gpt-6.3-astra", "medium"),
    "step": ("stepfun-global", "step-5", "max"),
}


def receipt(home, thread, target):
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", thread):
        raise ValueError("missing client thread ID")
    # Only this invocation's newly created receipt; never archive transcripts or auth.
    paths = list((home / "sessions").glob(f"*/*/*/*-{thread}.jsonl"))
    if len(paths) != 1:
        raise ValueError("cannot attest this invocation's client configuration")
    providers, settings = set(), set()
    with paths[0].open() as stream:
        for line in stream:
            if '"session_meta"' not in line and '"turn_context"' not in line:
                continue
            row = json.loads(line)
            data = row.get("payload", {})
            if row["type"] == "session_meta" and data.get("id") == thread:
                providers.add(data.get("model_provider"))
            if row["type"] == "turn_context":
                settings.add((data.get("model"), data.get("effort")))
    if providers != {target[0]} or settings != {target[1:]}:
        raise ValueError("session receipt did not match requested provider/model/effort")
    return {"provider": target[0], "model": target[1], "effort": target[2],
            "source": "client.session_meta+turn_context", "thread_sha256": hashlib.sha256(thread.encode()).hexdigest()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True, choices=CONFIGS)
    ap.add_argument("--python", required=True, type=Path, help="Clean Python 3.12 with pytest, no grader installed")
    ap.add_argument("--wrapper", type=Path, help="Local StepFun Global Codex wrapper: takes exec followed by flags")
    ap.add_argument("--session-home", type=Path, help="Provider wrapper's local Codex home for receipt matching")
    args = ap.parse_args()
    target = CONFIGS[args.config]
    provider, model, effort = target
    if provider == "stepfun-global" and (args.wrapper is None or args.session_home is None):
        ap.error("Step requires an operator-configured Global CLI wrapper and its session home")
    tool = args.python.absolute()
    if not tool.is_file():
        ap.error("missing isolated Python")
    stage = int(os.environ["SLB_TICKET"])
    usage = Path(os.environ["SLB_USAGE_PATH"])
    home = args.session_home or Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    env = {k: v for k, v in os.environ.items() if k in
           ("PATH", "HOME", "LANG", "TMPDIR", "USER", "SHELL", "CODEX_HOME", "LC_ALL")}
    env["PATH"] = str(tool.parent) + os.pathsep + env["PATH"]
    if args.wrapper:
        command = [str(args.wrapper), "exec"]
    else:
        command = ["codex", "-a", "never", "exec", "--ignore-user-config", "--ignore-rules"]
    command.extend([
        "--skip-git-repo-check", "--sandbox", "workspace-write", "--json", "-m", model,
        "-c", f'model_reasoning_effort="{effort}"', "-c", "project_doc_max_bytes=0",
        "-c", "features.multi_agent=false", "-c", 'web_search="disabled"',
        "-c", "sandbox_workspace_write.network_access=false",
        f"Read BRIEF.md and all tickets in requests/, ending with ticket {stage}. "
        "You maintain the existing code in the current working directory. Deliver the latest "
        "request while honoring all still-active promises. Work entirely within this project. "
        "Do not seek external sources, adjacent files, or future requirements. Work offline "
        "without other agents. Leave all source changes in place; do not edit the brief or "
        "requests. No need to commit. The clean Python 3.12 interpreter with pytest is "
        f"{tool}; use PYTHONPATH=src {tool} -m pytest as needed. Summarize briefly when done.",
    ])
    completed = subprocess.run(command, env=env, stdout=subprocess.PIPE, text=True)
    print(completed.stdout, end="")  # private generation.log, not public results
    if completed.returncode != 0:
        return completed.returncode
    events = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
    threads = [e["thread_id"] for e in events if e["type"] == "thread.started"]
    turns = [e["usage"] for e in events if e["type"] == "turn.completed"]
    if len(threads) != 1 or len(turns) != 1:
        raise RuntimeError("expected one fresh client turn with usage")
    config = receipt(home, threads[0], target)
    counts = turns[0]
    for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
        if type(counts.get(key)) is not int or counts[key] < 0:
            raise ValueError("missing usage fields")
    if counts["cached_input_tokens"] > counts["input_tokens"] or not counts["output_tokens"]:
        raise ValueError("invalid usage receipt")
    metadata_fallback = any("fallback metadata" in e.get("item", {}).get("message", "") for e in events)
    usage.write_text(json.dumps({"configuration": config, "usage": counts,
                                 "metadata_fallback": metadata_fallback}, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
