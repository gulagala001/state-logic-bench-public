#!/usr/bin/env python3
"""Codex CLI adapter for exported SLB tasks."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from dsh_contestant import (
    TRACKS,
    _collect_submission,
    _prepare_output,
    _prepare_task,
    _run_streaming,
    _write_optional_usage,
    parse_codex_tokens_from_text,
)


def _parse_codex_events(stdout: str) -> tuple[str, dict | None]:
    """Extract the final message and cumulative completed-turn usage from JSONL."""
    final_message = ""
    usage = None
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                final_message = item["text"]
        if event.get("type") == "turn.completed":
            usage = event.get("usage")
    if not isinstance(usage, dict):
        return final_message, None

    tokens_in = usage.get("input_tokens")
    cached = usage.get("cached_input_tokens")
    writes = usage.get("cache_write_input_tokens", 0)
    tokens_out = usage.get("output_tokens")
    if not all(type(value) is int and value >= 0 for value in (tokens_in, cached, writes, tokens_out)):
        return final_message, None
    fresh = tokens_in - cached
    if not 0 <= writes <= fresh or tokens_in + tokens_out == 0:
        return final_message, None
    return final_message, {
        "source": "codex_cli_split",
        "input_tokens": fresh,
        "output_tokens": tokens_out,
        "cache_read_tokens": cached,
        "cache_write_tokens": writes,
        # Keep the same non-cached input + output total as the CLI text footer.
        "total_tokens": fresh + tokens_out,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Codex CLI contestant adapter for StateLogic-Bench")
    parser.add_argument("--export-dir", required=True, help="Path to exported public task package")
    parser.add_argument("--output", required=True, help="Destination path for submission artifact")
    parser.add_argument("--track", required=True, choices=TRACKS)
    parser.add_argument("--profile", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--effort", default="xhigh")
    parser.add_argument(
        "--sandbox",
        default="workspace-write",
        choices=("workspace-write", "danger-full-access", "read-only", "bypass"),
        help="Codex inner sandbox mode; use 'bypass' inside an externally sandboxed Docker container.",
    )
    parser.add_argument(
        "--codex-config",
        action="append",
        default=[],
        help="Repeatable key=value passed as `-c <key=value>` to codex exec.",
    )
    parser.add_argument("--codex-bin", default=os.environ.get("SLB_CODEX_BIN", "codex"))
    parser.add_argument(
        "--no-clean",
        action="store_true",
        help="Disable clean-harness flags (-a never / --ignore-user-config / --ignore-rules)",
    )
    args = parser.parse_args()

    env_model = os.environ.get("SLB_CONTESTANT_MODEL")
    resolved_model = args.model or env_model or "gpt-6.2-sol"
    if resolved_model == "step-5-global":
        if args.effort != "max":
            parser.error("step-5-global requires --effort max")
    elif not re.fullmatch(r"gpt-6\.(?:3-astra|2-(?:astra|sol)|1-[a-z0-9-]+)", resolved_model):
        parser.error(f"Unsupported Codex contestant model: {resolved_model!r}")
    if any(item.partition("=")[0].strip() in {"model", "model_reasoning_effort"}
           for item in args.codex_config):
        parser.error("Set model and effort with --model and --effort, not --codex-config")
    if args.model and env_model and args.model != env_model:
        print(
            f"Error: --model {args.model!r} disagrees with SLB_CONTESTANT_MODEL={env_model!r}",
            file=sys.stderr,
        )
        return 2

    try:
        output = _prepare_output(Path(args.output))
        task = _prepare_task(Path(args.export_dir), args.track, args.profile)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    cmd = [args.codex_bin]
    if not args.no_clean and args.sandbox != "bypass":
        cmd.extend(["-a", "never"])
    cmd.extend([
        "exec",
        *([] if args.no_clean else ["--ignore-user-config", "--ignore-rules"]),
        "--ephemeral",
        "--skip-git-repo-check",
    ])
    if args.sandbox == "bypass":
        cmd.extend(["--dangerously-bypass-approvals-and-sandbox", "-c", 'approval_policy="never"'])
    else:
        cmd.extend(["--sandbox", args.sandbox])
    cmd.extend([
        "-m",
        str(resolved_model),
        "-c",
        f'model_reasoning_effort="{args.effort}"',
    ])
    for cfg_item in args.codex_config:
        cmd.extend(["-c", str(cfg_item)])
    cmd.extend([
        "-C",
        str(task.cwd),
    ])
    capture_usage = bool(os.environ.get("SLB_USAGE_PATH"))
    if capture_usage:
        cmd.append("--json")
    if task.cwd != task.export_dir:
        cmd.extend(["--add-dir", str(task.export_dir)])
    cmd.append(task.prompt)

    try:
        rc, out_text, err_text = _run_streaming(cmd, cwd=task.cwd, env=task.contestant_env())

        if capture_usage:
            final_message, usage = _parse_codex_events(out_text)
            usage = usage or parse_codex_tokens_from_text(err_text + "\n" + out_text)
            if usage:
                _write_optional_usage(usage)
            out_text = final_message or out_text

        if rc != 0:
            return rc
        return _collect_submission(task, output, out_text)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
