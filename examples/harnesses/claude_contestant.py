#!/usr/bin/env python3
"""Claude Code adapter. Bare mode needs API credentials; --no-bare uses the ambient session."""

from __future__ import annotations

import argparse
import json
import os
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
)

_EFFORT_CHOICES = ("low", "medium", "high", "xhigh", "max")


def _parse_claude_json(stdout: str) -> tuple[str, dict | None]:
    """Extract the final text result and split token usage from `claude -p --output-format json`."""
    payload = None
    for candidate in (stdout.strip(), *reversed(stdout.splitlines())):
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and ("result" in obj or "usage" in obj):
            payload = obj
            break
    if payload is None:
        return stdout, None

    final_message = payload.get("result")
    if not isinstance(final_message, str):
        final_message = ""

    raw_usage = payload.get("usage")
    if not isinstance(raw_usage, dict):
        return final_message, None

    fresh_in = raw_usage.get("input_tokens")
    out_tok = raw_usage.get("output_tokens")
    cache_read = raw_usage.get("cache_read_input_tokens", 0)
    cache_write = raw_usage.get("cache_creation_input_tokens", 0)
    if not all(type(v) is int and v >= 0 for v in (fresh_in, out_tok, cache_read, cache_write)):
        return final_message, None
    # Claude API reports `input_tokens` (uncached fresh) and `cache_creation_input_tokens` separately.
    # Mirror SLB's `sync_active_results.py` invariant: `0 <= cache_write_tokens <= input_tokens`.
    total_uncached_in = fresh_in + cache_write
    if total_uncached_in + out_tok + cache_read == 0:
        return final_message, None
    return final_message, {
        "source": "claude_cli_json",
        "input_tokens": total_uncached_in,
        "output_tokens": out_tok,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "total_tokens": total_uncached_in + out_tok,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Claude Code CLI contestant adapter for StateLogic-Bench")
    parser.add_argument("--export-dir", required=True, help="Path to exported public task package")
    parser.add_argument("--output", required=True, help="Destination path for submission artifact")
    parser.add_argument("--track", required=True, choices=TRACKS)
    parser.add_argument("--profile", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--effort", default="max", choices=_EFFORT_CHOICES)
    parser.add_argument("--claude-bin", default=os.environ.get("SLB_CLAUDE_BIN", "claude"))
    parser.add_argument(
        "--no-bare",
        action="store_true",
        help="Disable --bare (keeps --disable-slash-commands and --no-session-persistence)",
    )
    parser.add_argument(
        "--permission-mode",
        default="bypassPermissions",
        choices=("bypassPermissions", "acceptEdits", "dontAsk", "auto"),
    )
    args = parser.parse_args()

    env_model = os.environ.get("SLB_CONTESTANT_MODEL")
    resolved_model = args.model or env_model
    if not resolved_model:
        print("Error: --model or SLB_CONTESTANT_MODEL is required", file=sys.stderr)
        return 2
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

    cmd = [
        args.claude_bin,
        "-p",
        "--no-session-persistence",
        "--disable-slash-commands",
        "--permission-mode",
        args.permission_mode,
        "--model",
        str(resolved_model),
        "--effort",
        str(args.effort),
    ]
    if not args.no_bare:
        cmd.append("--bare")
    capture_usage = bool(os.environ.get("SLB_USAGE_PATH"))
    if capture_usage:
        cmd.extend(["--output-format", "json"])
    if task.cwd != task.export_dir:
        cmd.extend(["--add-dir", str(task.export_dir)])
    cmd.append(task.prompt)

    try:
        rc, out_text, _err_text = _run_streaming(cmd, cwd=task.cwd, env=task.contestant_env())
        if capture_usage:
            final_message, usage = _parse_claude_json(out_text)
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
