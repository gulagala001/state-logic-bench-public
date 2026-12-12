#!/usr/bin/env python3
"""DSH headless adapter. Pass absolute paths because each export is a fresh working directory."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml

DEFAULT_DSH_BIN = "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
TRACKS = ("B", "C", "A1", "A2")
_DESIGN_KERNEL = "v2_design_kernel"
_HTTP_SQLITE = "v2_http_sqlite"
_CLI_DAEMON = "v2_cli_daemon"
_PAIRED_A = "v2_paired_a"
_DESIGN_KERNEL_PUBLIC_INPUTS: dict[str, tuple[str, ...]] = {
    "python": ("prompt.md", "contract.py", "solution.py"),
    "typescript": ("prompt.md", "contract.ts", "solution.ts"),
    "go": ("prompt.md", "go.mod", "contract.go", "solution.go"),
    "rust": ("prompt.md", "Cargo.toml", "src/contract.rs", "src/lib.rs"),
}
_DESIGN_KERNEL_SOLUTION_FILE: dict[str, str] = {
    "python": "solution.py",
    "typescript": "solution.ts",
    "go": "solution.go",
    "rust": "src/lib.rs",
}
_CLI_DAEMON_SKIP_DIRS = frozenset({"target", "node_modules", "__pycache__", ".git", ".pytest_cache"})
_CLI_DAEMON_SKIP_ROOT_FILES = frozenset({"intent.md", "task_public.json"})
_PUBLIC_INPUTS = {
    (_DESIGN_KERNEL, "B"): ("prompt.md",),
    (_HTTP_SQLITE, "C"): ("server.py",),
    (_CLI_DAEMON, "C"): ("intent.md",),
    (_PAIRED_A, "A1"): ("a1_prompt.md", "a1_scenarios.json", "a1_schema.json"),
    (_PAIRED_A, "A2"): ("a2_prompt.md",),
}


@dataclass(frozen=True)
class _Task:
    export_dir: Path
    cwd: Path
    track: str
    task_format: str | None
    prompt: str
    base_head: str | None = None
    language: str = "python"
    a1_mode: str = "state_machine"

    def contestant_env(self) -> dict[str, str] | None:
        if self.cwd == self.export_dir:
            return None
        # Model-side Git invocations must not inherit a host repository or discover
        # one above the public package. A2 has its own .git; A1 needs none.
        return {**_git_env(), "GIT_CEILING_DIRECTORIES": str(self.export_dir)}


def _extract_json_fallback(text: str, *, track: str = "B", a1_mode: str = "state_machine") -> str | None:
    """Find the last supported JSON submission in a fenced block or plain stdout."""
    blocks = re.findall(r"```(?:json)?\s*\n(.*?)\n```", text, flags=re.S)
    for block in [*reversed(blocks), text.strip()]:
        try:
            obj = json.loads(block)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if track == "B" and "states" in obj:
            return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
        if track == "A1" and _is_a1_submission(obj, a1_mode=a1_mode):
            return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
    return None


def _is_a1_submission(obj: dict, *, a1_mode: str = "state_machine") -> bool:
    preds = obj.get("scenario_predictions")
    if not (
        isinstance(preds, dict)
        and bool(preds)
        and all(
            isinstance(row, dict)
            and row.keys() == {"observed_outcome", "violates_contract"}
            and isinstance(row["observed_outcome"], str)
            and isinstance(row["violates_contract"], bool)
            for row in preds.values()
        )
    ):
        return False
    if a1_mode == "exec_repro":
        if obj.keys() != {"scenario_predictions", "repro_test"}:
            return False
        repro = obj.get("repro_test")
        return (
            isinstance(repro, dict)
            and repro.keys() == {"path", "content"}
            and isinstance(repro["path"], str)
            and bool(repro["path"].strip())
            and isinstance(repro["content"], str)
            and bool(repro["content"].strip())
        )
    identifiers = ("state_carriers", "affected_entrypoints")
    allowed = {"scenario_predictions", *identifiers, "reconstructed_state_machine"}
    required = {"scenario_predictions", *identifiers}
    return (
        required.issubset(obj.keys())
        and obj.keys().issubset(allowed)
        and all(
            isinstance(obj[name], list) and all(isinstance(item, str) and item.strip() for item in obj[name])
            for name in identifiers
        )
        and (
            "reconstructed_state_machine" not in obj
            or isinstance(obj["reconstructed_state_machine"], dict)
        )
    )


def _regular_file(path: Path, *, optional: bool = False) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        if optional:
            return False
        raise
    if not stat.S_ISREG(mode):
        raise ValueError(f"Expected a regular, non-symlinked file: {path}")
    return True


def _read_regular_file(path: Path, *, optional: bool = False) -> bytes | None:
    if not _regular_file(path, optional=optional):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError(f"Expected a regular file: {path}")
        return handle.read()


def _write_output(path: Path, content: bytes, *, executable: bool = False) -> None:
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError(f"Submission parent directory changed: {path.parent}")
    _regular_file(path, optional=True)
    # Replace rather than truncating an existing file (which might be a hard link).
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            temp.chmod(0o755 if executable else 0o644)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def _prepare_output(path: Path) -> Path:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        mode = None
    if mode is not None and not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
        raise ValueError(f"Expected a regular file or directory output path: {path}")
    path = path.parent.resolve() / path.name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _write_output_workspace(src_dir: Path, dst_dir: Path) -> None:
    if dst_dir.parent.resolve(strict=True) != dst_dir.parent:
        raise ValueError(f"Submission parent directory changed: {dst_dir.parent}")
    if dst_dir.is_symlink():
        raise ValueError(f"Refusing symlink output directory: {dst_dir}")
    staging = Path(tempfile.mkdtemp(prefix=".slb_ws_", dir=dst_dir.parent))
    try:
        for root, dirs, files in os.walk(src_dir, followlinks=False, onerror=_raise_walk_error):
            root_p = Path(root)
            rel_dir = root_p.relative_to(src_dir)
            dirs[:] = sorted(d for d in dirs if d not in _CLI_DAEMON_SKIP_DIRS)
            for d in list(dirs):
                if (root_p / d).is_symlink():
                    raise ValueError(f"Refusing symlink directory in workspace submission: {rel_dir / d}")
            target_dir = staging / rel_dir
            target_dir.mkdir(parents=True, exist_ok=True)
            for fname in sorted(files):
                if rel_dir == Path(".") and fname in _CLI_DAEMON_SKIP_ROOT_FILES:
                    continue
                src_file = root_p / fname
                if src_file.is_symlink():
                    raise ValueError(f"Refusing symlink file in workspace submission: {rel_dir / fname}")
                if not stat.S_ISREG(src_file.lstat().st_mode):
                    raise ValueError(f"Refusing non-regular file in workspace submission: {rel_dir / fname}")
                shutil.copy2(src_file, target_dir / fname)
        if dst_dir.exists():
            if dst_dir.is_dir():
                shutil.rmtree(dst_dir)
            else:
                dst_dir.unlink()
        staging.rename(dst_dir)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def _git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="slb", GIT_AUTHOR_EMAIL="slb@local",
        GIT_COMMITTER_NAME="slb", GIT_COMMITTER_EMAIL="slb@local",
    )
    return env


def _git(cwd: Path, *args: str) -> bytes:
    cmd = [
        "git", f"--git-dir={cwd / '.git'}", f"--work-tree={cwd}",
        "-c", "core.autocrlf=false", "-c", f"core.hooksPath={os.devnull}", *args,
    ]
    result = subprocess.run(cmd, cwd=cwd, env=_git_env(), capture_output=True, timeout=30)
    if result.returncode:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"git {args[0]} failed in {cwd}: {message}")
    return result.stdout


def _real_dir(path: Path) -> None:
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError(f"Expected a real, non-symlinked directory: {path}")


def _raise_walk_error(error: OSError) -> None:
    raise error


def _check_workspace(workspace: Path, *, allow_git: bool) -> None:
    _real_dir(workspace.parent)
    _real_dir(workspace)
    for root, dirs, files in os.walk(workspace, onerror=_raise_walk_error):
        parent = Path(root)
        for name in dirs + files:
            path = parent / name
            if name.casefold() == ".git":
                if not (allow_git and parent == workspace and name == ".git"):
                    raise ValueError(f"Unexpected Git metadata: {path}")
                _real_dir(path)
                dirs.remove(name)
            elif path.is_symlink():
                # Pinned paired exports can contain self-contained tracked links.
                target = path.resolve(strict=True)
                if (Path(os.readlink(path)).is_absolute() or not target.is_relative_to(workspace)
                        or any(part.casefold() == ".git" for part in target.relative_to(workspace).parts)):
                    raise ValueError(f"Workspace symlink escapes the public source tree: {path}")
            elif name in files:
                _regular_file(path)


def _check_git_dir(git_dir: Path) -> None:
    _real_dir(git_dir)
    for redirect in ("commondir", "gitdir", "objects/info/alternates", "objects/info/http-alternates"):
        path = git_dir / redirect
        if path.is_symlink() or path.exists():
            raise ValueError(f"Unexpected Git repository redirect: {path}")
    for root, dirs, files in os.walk(git_dir, onerror=_raise_walk_error):
        for name in dirs + files:
            path = Path(root) / name
            if name in dirs:
                _real_dir(path)
            else:
                _regular_file(path)


def _prepare_a2(workspace: Path, *, paired: bool) -> str:
    git_dir = workspace / ".git"
    if paired and not (git_dir.exists() or git_dir.is_symlink()):
        _git(workspace, "init", "--quiet", "--template=")
        _git(workspace, "add", "-f", "-A")  # Baseline includes tracked-but-ignored files.
        _git(workspace, "commit", "--quiet", "--allow-empty", "-m", "base snapshot")
    _check_git_dir(git_dir)  # Legacy A2 must already have the exporter's own Git baseline.
    head = _git(workspace, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    if paired and _git(workspace, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError(f"Paired A2 workspace is not clean: {workspace}")
    return head


def _prepare_task(export_dir: Path, track: str, profile: str | None) -> _Task:
    _real_dir(export_dir)
    export_dir = export_dir.resolve()
    raw_meta = _read_regular_file(export_dir / "task_public.json", optional=True)
    meta = json.loads(raw_meta.decode("utf-8")) if raw_meta is not None else {}
    if not isinstance(meta, dict):
        raise ValueError("task_public.json must be a JSON object")
    task_format = meta.get("task_format")
    language = str(meta.get("language", "python"))
    if "task_format" in meta:
        if not isinstance(task_format, str) or (task_format, track) not in _PUBLIC_INPUTS:
            raise ValueError(f"Unsupported task_format {task_format!r} for Track {track}")
        if meta.get("track") != track or (task_format == _PAIRED_A and meta.get("part") != track):
            raise ValueError(f"Public metadata disagrees with --track {track}")
        for name in _PUBLIC_INPUTS[task_format, track]:
            _regular_file(export_dir / name)
        if task_format == _DESIGN_KERNEL and track == "B":
            if language not in _DESIGN_KERNEL_PUBLIC_INPUTS:
                raise ValueError(f"Unsupported Track B language: {language!r}")
            for name in _DESIGN_KERNEL_PUBLIC_INPUTS[language]:
                _regular_file(export_dir / name)
        if task_format == _HTTP_SQLITE and track == "C":
            spec_file = meta.get("spec_file", "design_spec.md")
            if spec_file not in ("design_spec.md", "intent.md"):
                raise ValueError(f"Unsupported Track C spec_file: {spec_file!r}")
            _regular_file(export_dir / spec_file)
    elif track == "A1" or meta.get("track", track) != track:
        raise ValueError(f"Public metadata disagrees with --track {track}")
    if track == "C" and task_format != _CLI_DAEMON and language != "python":
        raise ValueError(f"Track C ({task_format or 'legacy'}) supports Python only (exported language={language!r})")
    if task_format == _CLI_DAEMON and language not in ("python", "typescript", "rust", "go"):
        raise ValueError(f"Unsupported v2_cli_daemon language: {language!r}")

    if task_format is None:
        # Keep supporting older/ad-hoc exports, but never follow a link for an
        # input the legacy prompt asks the model to open.
        for name in {
            "B": ("prompt.md", "interface.json", "ir_spec.md", "candidate.template.json"),
            "C": ("prompt.md", "interface.json", "protocol.md", "candidate.py"),
            "A2": ("prompt.md",),
        }[track]:
            _regular_file(export_dir / name, optional=True)

    cwd = export_dir
    base_head = None
    if track in ("A1", "A2"):
        cwd = export_dir / "workspace"
        _check_workspace(cwd, allow_git=track == "A2")
        if track == "A2":
            base_head = _prepare_a2(cwd, paired=task_format == _PAIRED_A)
    profile = profile or ("functional" if task_format in (_HTTP_SQLITE, _CLI_DAEMON) else "sequential")
    a1_mode = str(meta.get("a1_mode", "state_machine")) if track == "A1" else "state_machine"
    return _Task(export_dir, cwd, track, task_format, _build_prompt(track, profile, pub_meta=meta), base_head, language, a1_mode)


def _collect_submission(task: _Task, output: Path, stdout: str) -> int:
    _real_dir(task.export_dir)
    if task.export_dir.resolve() != task.export_dir:
        raise ValueError(f"Public export directory changed: {task.export_dir}")
    if task.track == "A2":
        _check_workspace(task.cwd, allow_git=True)
        _check_git_dir(task.cwd / ".git")
        for root, dirs, _ in os.walk(task.cwd, onerror=_raise_walk_error):
            for name in dirs[:]:
                if name == ".git":
                    dirs.remove(name)
                elif name in ("__pycache__", ".pytest_cache"):
                    dirs.remove(name)
                    cache = Path(root) / name
                    if not cache.is_symlink():
                        shutil.rmtree(cache)
        _git(task.cwd, "add", "-N", "-A")
        assert task.base_head is not None
        patch = _git(
            task.cwd,
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            task.base_head,
            "--",
            ".",
            ":(exclude)candidate.patch",
        )
        _write_output(output, patch)
        return 0

    if task.task_format == _CLI_DAEMON and task.track == "C":
        _write_output_workspace(task.export_dir, output)
        return 0

    if task.task_format == _DESIGN_KERNEL and task.track == "B":
        name = _DESIGN_KERNEL_SOLUTION_FILE.get(task.language, "solution.py")
    else:
        name = {
            (_HTTP_SQLITE, "C"): "server.py",
            (_PAIRED_A, "A1"): "a1_submission.json",
            (None, "B"): "candidate_submission.json",
            (None, "C"): "candidate.py",
        }[task.task_format, task.track]
    data = _read_regular_file(task.export_dir / name, optional=True)
    if data is not None:
        _write_output(output, data, executable=task.track == "C")
        return 0
    if task.track == "A1" or (task.track == "B" and task.task_format is None):
        fallback = _extract_json_fallback(stdout, track=task.track, a1_mode=task.a1_mode)
        if fallback is not None:
            _write_output(output, fallback.encode("utf-8"))
            return 0
    # The client completed successfully. An absent answer is an invalid
    # submission, not an infrastructure interruption. Never reuse stale output.
    if output.exists() or output.is_symlink():
        raise ValueError(f"Refusing stale submission at {output}")
    print(f"No submission produced: {name}", file=sys.stderr)
    return 0


def _build_prompt(track: str, profile: str, *, pub_meta: Optional[dict] = None) -> str:
    meta = pub_meta or {}
    task_format = meta.get("task_format")
    language = str(meta.get("language", "python"))
    if task_format == _DESIGN_KERNEL and track == "B":
        if language == "python":
            return (
                "You are solving a StateLogic-Bench v2 Track B Python design-kernel task.\n"
                "Work only in the current public export directory. Do not inspect parent directories or search the web.\n"
                "Read `prompt.md`, the public API in `contract.py`, and the starter `solution.py`. "
                "Implement the specified API and behavior in `solution.py` using the Python standard library and "
                "the public contract. Leave `contract.py` unchanged. `solution.py` is the only submitted file.\n"
                "Run local Python or pytest self-tests for representative public flows, including concurrent "
                "interleavings and cancellation or recovery where applicable. Verify that legitimate work makes "
                "progress and leave the final code in `solution.py`."
            )
        if language == "typescript":
            return (
                "You are solving a StateLogic-Bench v2 Track B TypeScript (Node 24 native strip-types) design-kernel task.\n"
                "Work only in the current public export directory. Do not inspect parent directories or search the web.\n"
                "Read `prompt.md`, the public contract in `contract.ts`, and the starter `solution.ts`. "
                "Implement the specified API and behavior in `solution.ts` using only standard TypeScript and Node.js built-ins "
                "(no third-party packages; avoid TypeScript `enum` and parameter properties so Node 24 executes `.ts` directly). "
                "Leave `contract.ts` unchanged. `solution.ts` is the only submitted file.\n"
                "Run local Node 24 self-tests for representative public flows, including concurrency, cancellation, and recovery, "
                "and leave the final code in `solution.ts`."
            )
        if language == "go":
            return (
                "You are solving a StateLogic-Bench v2 Track B Go design-kernel task.\n"
                "Work only in the current public export directory. Do not inspect parent directories or search the web.\n"
                "Read `prompt.md`, `go.mod`, the public contract in `contract.go`, and the starter `solution.go`. "
                "Implement the specified API and behavior in `solution.go` using only the Go standard library "
                "(no external dependencies). Leave `go.mod` and `contract.go` unchanged. `solution.go` is the only submitted file.\n"
                "Run local `go test` / `go vet` self-tests for representative public flows, concurrency interleavings, and recovery, "
                "and leave the final code in `solution.go`."
            )
        if language == "rust":
            return (
                "You are solving a StateLogic-Bench v2 Track B Rust design-kernel task.\n"
                "Work only in the current public export directory. Do not inspect parent directories or search the web.\n"
                "Read `prompt.md`, `Cargo.toml`, the public contract in `src/contract.rs`, and the starter `src/lib.rs`. "
                "Implement the specified API and behavior in `src/lib.rs` using only the Rust standard library "
                "(no external crates). Leave `Cargo.toml` and `src/contract.rs` unchanged. `src/lib.rs` is the only submitted file.\n"
                "Run local `cargo test --offline` / `rustc` self-tests for representative public flows, concurrency, and recovery, "
                "and leave the final code in `src/lib.rs`."
            )
    if task_format == _CLI_DAEMON and track == "C":
        lang_guidance = {
            "typescript": (
                "Implement the complete multi-file TypeScript (Node 24 native strip-types; use Node built-ins such as "
                "`node:sqlite` and any packages already pre-installed in the workspace; no network installs; "
                "avoid TS `enum` and parameter properties) CLI/daemon in the current directory."
            ),
            "rust": (
                "Implement the complete multi-file Rust (standard library plus any crates already vendored in "
                "`Cargo.toml`/`vendor/`; build offline via `cargo build --offline`, no network downloads) "
                "CLI/daemon in the current directory."
            ),
            "go": (
                "Implement the complete multi-file Go (standard library plus any modules already vendored in "
                "`go.mod`/`vendor/`; build offline via `go build -mod=vendor .` when `vendor/` exists or `go build .`, "
                "no network downloads) CLI/daemon in the current directory."
            ),
            "python": (
                "Implement the complete multi-file Python (standard library plus any packages already pre-installed "
                "in the Python environment; no network installs) CLI/daemon in the current directory."
            ),
        }.get(language, f"Implement the complete multi-file {language} CLI/daemon in the current directory.")
        return (
            f"You are solving a StateLogic-Bench v2 Track C multi-file {language} program realization task.\n"
            "Work only in the current public export directory. Do not inspect parent directories or search the web.\n"
            f"Read `intent.md` and inspect all starter source files in the current directory. {lang_guidance} "
            "Keep the public CLI entrypoints and flags compatible with `intent.md`. "
            "The entire project directory (excluding build artifacts like `target/`, `node_modules/`, and `intent.md`/`task_public.json`) "
            "will be submitted and graded.\n"
            f"Selected grading profile: {profile or 'functional'}. Exercise the program thoroughly locally across normal flows, "
            "multi-process concurrency, lock contention, atomic persistence, and abrupt `SIGKILL` crash recovery before finishing."
        )
    if task_format == _HTTP_SQLITE and track == "C":
        spec_file = meta.get("spec_file", "design_spec.md")
        return (
            "You are solving a StateLogic-Bench v2 Track C real-world service realization task.\n"
            "Work only in the current public export directory. Do not inspect parent directories or search the web.\n"
            f"Read `{spec_file}` and the starter prototype `server.py`, then turn it into a complete, reliable, "
            "production-usable Python service in `server.py` using the Python standard library. Keep "
            "`python3 server.py --host HOST --port PORT --db PATH --downstream-url URL` working and preserve "
            "compatibility with the public HTTP entrypoints. Use the supplied `--db` SQLite path for durable state "
            "across restarts and the supplied `--downstream-url` for external calls. `server.py` is the only submitted file.\n"
            f"Selected grading profile: {profile or 'functional'}. Exercise the service thoroughly locally "
            "(normal flows, concurrent requests, failures, and abrupt restarts) and leave the final code in `server.py`."
        )
    if task_format == _PAIRED_A and track == "A1":
        if meta.get("a1_mode") == "exec_repro":
            target_path = meta.get("repro_target_path", "")
            selector = meta.get("repro_test_selector", "")
            repro_cmd = meta.get("repro_test_command", [])
            cmd_hint = " ".join(str(tok) for tok in repro_cmd) if isinstance(repro_cmd, list) else ""
            return (
                "You are solving StateLogic-Bench v3 paired Track A1 (executable bug reproduction & behavior diagnosis, not repair).\n"
                "Work only in the current `workspace/` source snapshot and the named public files one directory up. "
                "Do not inspect other directories or search the web.\n"
                "Read `../a1_prompt.md`, `../a1_scenarios.json`, `../a1_schema.json`, and `../task_public.json`. "
                "Inspect the pinned source to understand how it actually behaves as-is. Do NOT fix the production bug.\n"
                f"Write a standalone behavioral reproducer test for `{target_path}` (selector `{selector}`, "
                f"runner `{cmd_hint}`) that FAILS with a real assertion/test failure on this buggy base commit and "
                "will PASS once the underlying state bug is properly fixed (it must test runtime behavior, never source file bytes/hashes). "
                "You may test your reproducer temporarily inside `workspace/` to confirm it fails cleanly on base, then remove any temporary edits.\n"
                "Write `../a1_submission.json` strictly matching `../a1_schema.json` with both `scenario_predictions` and "
                f"`repro_test` (`path`: `{target_path}`, `content`: complete test source). "
                "Verify it parses with `python3 -m json.tool ../a1_submission.json`. If you cannot write the file, "
                "print the same JSON object in your final response."
            )
        return (
            "You are solving StateLogic-Bench v2 paired Track A1 (state-machine reconstruction & behavior diagnosis, not repair).\n"
            "Work only in the current `workspace/` source snapshot and the named public files one directory up. "
            "Do not inspect other directories or search the web.\n"
            "Read `../a1_prompt.md`, `../a1_scenarios.json`, and `../a1_schema.json`. Inspect the pinned source "
            "to understand how it actually behaves as-is (including any hidden runtime state machine and missing/broken "
            "transitions if required by `../a1_schema.json`), predict each public scenario outcome, and assess whether "
            "each violates the public contract. Do not modify the source or fix the bug.\n"
            "Write `../a1_submission.json` strictly matching `../a1_schema.json`. List concrete `state_carriers` and "
            "`affected_entrypoints` using repository-relative paths or qualified symbols, not prose. "
            "Verify it parses with `python3 -m json.tool ../a1_submission.json`. If you cannot write the file, "
            "print the same JSON object in your final response."
        )
    if track == "B":
        open_note = ""
        if meta.get("verification_mode") == "open_design":
            open_note = (
                "OPEN SYSTEM DESIGN NOTICE:\n"
                "- There is NO single mandated state table; you are evaluated across 4 automated gates:\n"
                "  (1) Safety redlines, (2) Anti-over-defense / zero false refusal & blast-radius isolation,\n"
                "  (3) Bounded self-healing liveness, and (4) Structural parsimony (no unreachable dead states,\n"
                "  no never-fired timers, and no redundant state bloat).\n\n"
            )
        return (
            "You are solving a StateLogic-Bench Track B formal state-machine modeling task.\n"
            "STRICT ISOLATION RULE: Work ONLY with files inside the current directory. "
            "Do NOT read parent directories, external paths, or search the web.\n\n"
            f"{open_note}"
            "Steps:\n"
            "1. Read `prompt.md`, `interface.json`, `ir_spec.md`, and `candidate.template.json` in the current directory.\n"
            "2. Design a complete, deterministic EFSM IR v0.1 JSON model implementing EVERY behavioral requirement, "
            "edge case, unmatched-event rule, timer cancellation rule, and same-tick priority rule in `prompt.md`.\n"
            "3. Carefully double-check every EFSM IR v0.1 rule in `ir_spec.md`:\n"
            "   - Keep `ir_version`, `id`, and `interface` identical to `candidate.template.json` / `interface.json`.\n"
            "   - No unknown JSON keys anywhere.\n"
            "   - Guards for the same `(state, event)` MUST be mutually exclusive.\n"
            "   - Every RHS in `assign` reads pre-transition `var.*`; for `enum` variables, quote enum literals inside "
            '     expression strings (e.g., `"assign": {"v": "\\"yes\\""}`).\n'
            "   - Use `\"internal\": true` on self-loops that MUST NOT reset active timers in a timed state.\n"
            "   - No chained comparisons (`a < b < c` is illegal; use `(a < b) && (b < c)`).\n"
            "4. Write the final valid JSON model to `candidate_submission.json` in the current directory and verify "
            "it parses as valid JSON with `python3 -m json.tool candidate_submission.json > /dev/null`.\n"
            "5. Finish once `candidate_submission.json` is written and verified."
        )
    if track == "C":
        extra = ""
        if profile == "concurrent":
            if meta.get("concurrent_isolation_required"):
                extra = (
                    "CONCURRENCY & CROSS-ENTITY ISOLATION REQUIREMENT (CRITICAL):\n"
                    "- Read the Concurrent Linearizability & Cross-Entity Isolation section in `protocol.md` carefully!\n"
                    "- Advertise `\"max_in_flight\": 16` (must be >= 2) inside `initialize` -> `capabilities`.\n"
                    "- When `initialize` params include `host_env` and `effect_contract`, invoke `downstream.apply` "
                    "for every contracted output using the request's `idempotency_key` (or `correlation_id`) and wait "
                    "for its completion BEFORE replying.\n"
                    "- DO NOT hold a global lock across `downstream.apply` I/O! Use per-entity/per-shard locks and "
                    "per-worker TCP sockets so a slow downstream on one entity NEVER stalls unrelated entities.\n"
                    "- Join worker threads cleanly on `tick`, `reset`, and `shutdown`.\n"
                )
            else:
                extra = (
                    "CONCURRENCY PROFILE REQUIREMENT (CRITICAL):\n"
                    "- You MUST advertise `\"max_in_flight\": 16` (must be >= 2!) inside `initialize` -> `capabilities`.\n"
                    "- Multiple JSON-RPC requests may arrive concurrently on `stdin` before earlier replies finish; "
                    "read/dispatch/respond safely while guaranteeing linearizable state transitions and preserving exact "
                    "JSON-RPC `id` and `correlation_id` on every response.\n"
                )
        elif profile == "crash_recovery":
            extra = (
                "CRASH-RECOVERY PROFILE REQUIREMENT (CRITICAL):\n"
                "- Read the Crash-Recovery & Host Environment Sidecar section in `protocol.md` VERY carefully!\n"
                "- Advertise `\"durable_storage\": true` and `\"idempotent_retry\": true` in `initialize` -> `capabilities`.\n"
                "- Connect to the authenticated TCP NDJSON `host_env` sidecar (`initialize.params.host_env` or "
                "`SLB_ENV_ADDR`/`SLB_ENV_TOKEN`), recover persisted state & resolve any `wal_pending` intent on startup, "
                "use a two-phase WAL (`storage.put`/`storage.sync` -> idempotent `downstream.apply` with retries on "
                "`DOWNSTREAM_TIMEOUT` -> persist `idem:<key>` + `state` -> `storage.delete('wal_pending')` -> `storage.sync`), "
                "and deduplicate retried `event`/`tick` requests by `idempotency_key`!\n"
            )
        return (
            "You are solving a StateLogic-Bench Track C executable state-machine implementation task.\n"
            "STRICT ISOLATION RULE: Work ONLY with files inside the current directory. "
            "Do NOT read parent directories, external paths, or search the web.\n\n"
            "Steps:\n"
            "1. Read `prompt.md`, `interface.json`, `protocol.md`, and `candidate.py` in the current directory.\n"
            f"{extra}"
            "2. Edit `candidate.py` in place to fully implement the task logic conforming strictly to ALL behavioral "
            "requirements, timing/timer cancellation, same-tick priority, unmatched policies, and JSON-RPC protocol rules.\n"
            "3. Self-test `candidate.py` via python3 by piping sample NDJSON `initialize`, `reset`, `event`, "
            "`tick`, and `shutdown` requests into `python3 -u candidate.py` to confirm zero syntax/runtime errors "
            "and correct outputs on key flows and same-tick boundaries.\n"
            "4. Finish once `candidate.py` is updated and self-tested."
        )
    if track == "A2":
        prompt_file = "a2_prompt.md" if task_format == _PAIRED_A else "prompt.md"
        if language in ("javascript", "typescript"):
            test_hint = (
                "NEVER modify existing test files, `package.json`, or test harness configuration.\n"
                "4. Run relevant `node --test` checks inside `workspace/` to verify existing tests pass and all "
            )
        elif language == "go":
            test_hint = (
                "NEVER modify existing `*_test.go` files, `go.mod`, or `go.sum`.\n"
                "4. Run relevant `go test` checks inside `workspace/` to verify existing tests pass and all "
            )
        elif language == "rust":
            test_hint = (
                "NEVER modify existing test files, `Cargo.toml`, or `Cargo.lock`.\n"
                "4. Run offline `rustc` / `cargo` verification inside `workspace/` to verify existing tests pass and all "
            )
        else:
            test_hint = (
                "NEVER modify existing test files, `conftest.py`, `pytest.ini`, or `pyproject.toml`.\n"
                "4. Run `pytest` inside `workspace/` to verify existing tests pass and all "
            )
        return (
            "You are solving a StateLogic-Bench Track A2 real-world bug-fixing task.\n"
            f"STRICT ISOLATION RULE: Work ONLY with `../{prompt_file}` and files inside the current `workspace/` Git repository. "
            "Do NOT inspect other directories or search the web.\n\n"
            "Steps:\n"
            f"1. Read `../{prompt_file}` carefully for all public behavioral requirements.\n"
            "2. Inspect the source files and existing tests in the current `workspace/` directory.\n"
            "3. Fix the bug(s) cleanly in the implementation source file(s) ONLY. "
            f"{test_hint}"
            f"new behavioral/concurrency/recovery edge cases in `../{prompt_file}` work cleanly.\n"
            "5. Leave your changes uncommitted in the working tree (do NOT commit or leave temporary test scripts "
            "in `workspace/`). Review `git diff` to verify it contains only the intended changes."
        )
    raise ValueError(f"Unsupported track: {track!r}")


def _run_streaming(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None,
) -> tuple[int, str, str]:
    """Run a contestant subprocess while streaming stdout/stderr live and capturing both."""
    import threading

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        bufsize=1,
    )
    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _pump(src, dst, bucket: list[str]) -> None:
        try:
            for chunk in iter(lambda: src.read(4096), ""):
                bucket.append(chunk)
                try:
                    dst.write(chunk)
                    dst.flush()
                except OSError:
                    pass
        finally:
            try:
                src.close()
            except OSError:
                pass

    t_out = threading.Thread(target=_pump, args=(proc.stdout, sys.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_pump, args=(proc.stderr, sys.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()
    try:
        rc = proc.wait()
    finally:
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
    return rc, "".join(out_chunks), "".join(err_chunks)


def _write_optional_usage(payload: dict) -> None:
    usage_env = os.environ.get("SLB_USAGE_PATH")
    if not usage_env or not payload:
        return
    try:
        dest = Path(usage_env)
        dest.parent.mkdir(parents=True, exist_ok=True)
        _write_output(dest, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    except Exception:
        pass


def parse_codex_tokens_from_text(text: str) -> dict | None:
    """Parse Codex CLI's `tokens used\\n123,456` footer from captured logs."""
    matches = re.findall(r"tokens\s+used\s*\n\s*([0-9][0-9,]*)", text, flags=re.I)
    if not matches:
        return None
    total = int(matches[-1].replace(",", ""))
    return {"total_tokens": total, "source": "codex_cli"}


# Node 24's zstdDecompressSync reads the first frame of a concatenated stream.
# Read each frame separately. Only numeric counters and session links leave Node.
_DSH_USAGE_READER = r"""
const fs = require("node:fs");
const zlib = require("node:zlib");
const magic = Buffer.from([0x28, 0xb5, 0x2f, 0xfd]);
const records = [];
for (const file of process.argv.slice(1)) {
  const buf = fs.readFileSync(file);
  let start = buf.indexOf(magic);
  let header;
  const row = {steps: 0, input_tokens: 0, output_tokens: 0,
    cache_read_tokens: 0, cache_write_tokens: 0, total_tokens: 0};
  while (start !== -1) {
    let end = buf.indexOf(magic, start + magic.length);
    let text;
    for (;;) {
      try {
        text = zlib.zstdDecompressSync(buf.subarray(start, end < 0 ? buf.length : end)).toString("utf8");
        break;
      } catch (err) {
        if (end < 0) throw err;
        end = buf.indexOf(magic, end + magic.length);
      }
    }
    start = end;
    for (const line of text.split("\n")) {
      if (!line.trim()) continue;
      const event = JSON.parse(line);
      if (event.type === "session") header = event;
      if (event.type !== "assistant/message") continue;
      const u = event.data?.usage ?? event.data?.message?.usage ?? event.usage;
      if (!u) continue;
      row.steps++;
      row.input_tokens += Number(u.inputTokens ?? u.input_tokens ?? 0);
      row.output_tokens += Number(u.outputTokens ?? u.output_tokens ?? 0);
      row.cache_read_tokens += Number(u.cacheReadTokens ?? u.cache_read_tokens ?? 0);
      row.cache_write_tokens += Number(u.cacheWriteTokens ?? u.cache_write_tokens ?? 0);
      row.total_tokens += Number(u.totalTokens ?? u.total_tokens ?? 0);
    }
  }
  if (!header?.id) throw Error("Missing DSH session header");
  records.push({id: header.id, parent: header.parentSession, created: header.createdAt,
                cwd: header.cwd, usage: row});
}
console.log(JSON.stringify(records));
"""


def parse_dsh_session_usage(cwd: Path, *, min_mtime: float = 0.0) -> dict | None:
    """Count one invocation's root session and its linked descendants exactly once."""
    try:
        resolved = str(cwd.resolve())
        slug = "--" + resolved.lstrip("/").replace("/", "-") + "--"
        root = Path.home() / ".dsh" / "sessions" / slug
        node = shutil.which("node")
        if not node or not root.is_dir():
            return None
        paths = [
            p for p in root.glob("*/session.v4.jsonl.zstd")
            if not p.parent.is_symlink() and not p.is_symlink() and p.stat().st_mtime >= min_mtime - 2
        ]
        if not paths:
            return None
        result = subprocess.run(
            [node, "-e", _DSH_USAGE_READER, *map(str, paths)],
            check=True, capture_output=True, text=True, timeout=15,
        )
        rows = json.loads(result.stdout)
        sessions = {r["id"]: r for r in rows if r["cwd"] == resolved and r["created"] >= (min_mtime - 2) * 1000}
        roots = [r for r in sessions.values() if not r.get("parent")]
        if not roots or (min_mtime and len(roots) != 1):
            return None  # Concurrent independent invocations cannot be attributed by directory alone.
        family = {max(roots, key=lambda r: r["created"])["id"]}
        while children := {key for key, row in sessions.items() if row.get("parent") in family} - family:
            family.update(children)
        usages = [sessions[key]["usage"] for key in family]
        if not all(u["steps"] and all(type(v) is int and v >= 0 for v in u.values()) for u in usages):
            return None
        totals = {k: sum(u[k] for u in usages) for k in usages[0]}
        if not totals["total_tokens"]:
            totals["total_tokens"] = sum(totals[k] for k in (
                "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
            ))
        if totals["total_tokens"] <= 0:
            return None
        return {**totals, "sessions": len(family), "source": "dsh_session"}
    except (OSError, subprocess.SubprocessError, TypeError, ValueError, KeyError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="DSH headless contestant adapter for StateLogic-Bench")
    parser.add_argument("--export-dir", required=True, help="Path to exported public task package")
    parser.add_argument("--output", required=True, help="Destination path for submission artifact")
    parser.add_argument("--track", required=True, choices=TRACKS)
    parser.add_argument("--profile", default=None)
    parser.add_argument("--provider", choices=("bailian-token-plan",), default="bailian-token-plan")
    parser.add_argument("--model", default=None)
    parser.add_argument("--effort", choices=("max",), default="max")
    parser.add_argument("--dsh-bin", default=os.environ.get("SLB_DSH_BIN", DEFAULT_DSH_BIN))
    parser.add_argument(
        "--no-subagents", action="store_true",
        help="Disable native DSH team and delegation tools for this invocation only",
    )
    args = parser.parse_args()

    env_model = os.environ.get("SLB_CONTESTANT_MODEL")
    resolved_model = args.model or env_model or "deepseek-v4.1-flash-1017"
    if resolved_model.strip().lower() == "deepseek-v4-pro-0813":
        print("Error: deepseek-v4-pro-0813 is forbidden; use deepseek-v4.1-flash-1017.", file=sys.stderr)
        return 2
    if args.model and env_model and args.model != env_model:
        print(
            f"Error: --model {args.model!r} disagrees with SLB_CONTESTANT_MODEL={env_model!r}",
            file=sys.stderr,
        )
        return 2

    dsh_bin = args.dsh_bin
    if not Path(dsh_bin).is_file():
        print(f"Error: dsh binary not found at {dsh_bin}", file=sys.stderr)
        return 2

    try:
        output = _prepare_output(Path(args.output))
        task = _prepare_task(Path(args.export_dir), args.track, args.profile)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    patch_dir = Path(tempfile.mkdtemp(prefix="slb_dsh_patch_"))
    try:
        patch_file = patch_dir / "model.yml"
        patch_obj = [
            {
                "id": "agent-default-model",
                "config": {
                    "provider": str(args.provider),
                    "model": str(resolved_model),
                    "reasoningEffort": str(args.effort),
                },
            }
        ]
        if args.no_subagents:
            patch_obj.extend({"id": name, "disabled": True} for name in (
                "tool-subagent", "tool-subagent-fork", "tool-subagent-control", "tool-agent-team",
            ))
        patch_file.write_text(yaml.safe_dump(patch_obj, sort_keys=False), encoding="utf-8")

        cmd = [
            dsh_bin,
            "--profile",
            "headless",
            "--patch",
            str(patch_file),
            "--permission-mode",
            "workspace-write",
            "--approval-policy",
            "never",
        ]
        if task.cwd != task.export_dir:
            cmd.extend(["--add-dir", str(task.export_dir)])
        cmd.append(task.prompt)

        import time as _time
        started_wall = _time.time()
        rc, out_text, _err_text = _run_streaming(cmd, cwd=task.cwd, env=task.contestant_env())

        if os.environ.get("SLB_USAGE_PATH"):
            usage = parse_dsh_session_usage(task.cwd, min_mtime=started_wall)
            if usage:
                _write_optional_usage(usage)

        if rc != 0:
            return rc

        return _collect_submission(task, output, out_text)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(patch_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
