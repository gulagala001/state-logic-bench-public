"""Track A2 (Real-World Wild Bug Fixing): isolated base-commit materialization, Git-verified patch
authorization, JUnit-verified F2P/P2P grading, and automated Ground Truth self-verification.

Implements Proposal v1.0 §4.1, §4.4, and §5.3:
- Pins exact 40-char hex `base_commit` SHA (rejects short/floating refs).
- Materializes `base_commit` directly from Git's tree object (`git ls-tree -r -z` + `git cat-file`)
  with sanitized isolated Git config — immune to `.gitattributes` `export-ignore`/`export-subst`,
  host global Git config, symlinks (`120000`), and submodules (`160000`).
- Freezes `test.patch` and `ground_truth.patch` bytes once at load time (zero TOCTOU), enforces
  disjoint file identity between public `prompt.md` and private assets, and rejects symlinked or
  overlapping export paths.
- Authorizes candidate patches via BOTH strict unified-diff parsing (supporting Git C-style quoted
  paths & octal escapes, rejecting invalid UTF-8 / binary / symlink modes / header-only empty diffs)
  AND Git's own authoritative `git diff --cached --raw -z` tree diff inside a strictly isolated
  sandbox Git repository (immune to outer host `.git` repos).
- Automatically protects ALL hidden `test.patch` files, ALL base `f2p_tests`/`p2p_tests` files,
  and standard Python/pytest runner bootstrap configs (`conftest.py`, `pytest.ini`, etc.).
- Verifies pytest and Node execution against JUnit XML (outside the workspace), and Go and Rust
  execution against native test output. Missing and skipped tests cannot satisfy the grading gates.
  Runs use bounded output capture, process/container cleanup, and a unified wall-clock deadline.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Literal, Mapping, Optional, Sequence, Set, Tuple, Union

from slb.core import parse_json_str
from slb.sandbox import (
    SandboxConfig,
    SandboxError,
    build_docker_client_env,
    check_docker_available,
    cleanup_docker_container,
    generate_container_name,
    resolve_docker_staging_root,
    wrap_a2_test_command_in_docker,
)
from slb.scoring import parse_strict_iso_date
from slb.core import TerminationReason, Verdict, VerificationReport

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_MAX_PATCH_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap
_MAX_CAPTURE_BYTES = 64 * 1024  # 64 KiB bounded tail per stream
_SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMROOT", "TEMP", "TMP")

_PROTECTED_HARNESS_FILENAMES = frozenset(
    {
        "conftest.py",
        "pytest.ini",
        "pyproject.toml",
        "setup.cfg",
        "tox.ini",
        "sitecustomize.py",
        "usercustomize.py",
    }
)


def _is_finite_pos(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _same_file_safe(a: Path, b: Path) -> bool:
    try:
        return a.exists() and b.exists() and os.path.samefile(a, b)
    except OSError:
        return False


def _paths_overlap(a: Path, b: Path) -> bool:
    if a == b:
        return True
    try:
        a.relative_to(b)
        return True
    except ValueError:
        pass
    try:
        b.relative_to(a)
        return True
    except ValueError:
        pass
    return False


def _resolve_contained(base_dir: Path, rel: str, label: str) -> Path:
    if not isinstance(rel, str) or not rel or rel != rel.strip():
        raise ValueError(f"A2 task field {label!r} must be a non-empty relative path")
    if Path(rel).is_absolute():
        raise ValueError(f"A2 task path {label}={rel!r} must be relative")
    p = (base_dir / rel).resolve()
    try:
        p.relative_to(base_dir)
    except ValueError as exc:
        raise ValueError(f"A2 task path {label}={rel!r} escapes task directory {base_dir}") from exc
    return p


def _read_bounded_utf8_strict(path: Path, max_bytes: int, label: str) -> Tuple[Optional[str], Optional[str]]:
    """Read file with pre-read size cap and strict UTF-8 decoding. Returns `(text, error)`."""
    try:
        st = path.stat()
    except OSError as exc:
        return None, f"Failed to stat {label}: {exc}"
    if st.st_size > max_bytes:
        return None, f"{label} ({st.st_size} bytes) exceeds max size {max_bytes} bytes"
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, f"Failed to read {label}: {exc}"
    if len(raw) > max_bytes:
        return None, f"{label} ({len(raw)} bytes) exceeds max size {max_bytes} bytes"
    try:
        return raw.decode("utf-8", errors="strict"), None
    except UnicodeDecodeError as exc:
        return None, f"{label} is not valid UTF-8: {exc}"


def _sanitized_subprocess_env(extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env: Dict[str, str] = {}
    for k in _SAFE_ENV_KEYS:
        if k in os.environ:
            env[k] = os.environ[k]
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def _isolated_git_env(git_dir: Optional[Path] = None, work_tree: Optional[Path] = None) -> Dict[str, str]:
    extra: Dict[str, str] = {
        "GIT_AUTHOR_NAME": "slb",
        "GIT_AUTHOR_EMAIL": "slb@local",
        "GIT_COMMITTER_NAME": "slb",
        "GIT_COMMITTER_EMAIL": "slb@local",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.autocrlf",
        "GIT_CONFIG_VALUE_0": "false",
    }
    if git_dir is not None:
        extra["GIT_DIR"] = str(git_dir)
    if work_tree is not None:
        extra["GIT_WORK_TREE"] = str(work_tree)
    return _sanitized_subprocess_env(extra)


def _remaining_timeout(checker_deadline: Optional[float], cap_seconds: float) -> Optional[float]:
    if checker_deadline is None:
        return cap_seconds
    rem = checker_deadline - time.monotonic()
    if rem <= 0:
        return None
    return min(rem, cap_seconds)


@dataclass(frozen=True)
class A2Budget:
    test_deadline_seconds: float = 120.0
    max_wall_seconds: float = 300.0

    def __post_init__(self) -> None:
        if not _is_finite_pos(self.test_deadline_seconds) or not _is_finite_pos(self.max_wall_seconds):
            raise ValueError("A2Budget deadlines must be finite numbers > 0")


@dataclass(frozen=True)
class A2TaskBundle:
    task_dir: Path
    task_id: str
    origin_date: str
    family: str
    tier: int
    quadrant: str
    capabilities: Tuple[str, ...]
    repo_path: Path
    base_commit: str
    test_command: Tuple[str, ...]
    f2p_tests: Tuple[str, ...]
    p2p_tests: Tuple[str, ...]
    test_patch_path: Path
    ground_truth_patch_path: Path
    prompt_path: Path
    test_patch_text: str
    ground_truth_patch_text: str
    forbidden_candidate_paths: FrozenSet[str]
    allow_candidate_config_paths: FrozenSet[str]
    budget: A2Budget
    raw_meta: Dict[str, Any]


@dataclass(frozen=True)
class A2VerificationStats:
    f2p_total: int = 0
    f2p_passed: int = 0
    p2p_total: int = 0
    p2p_passed: int = 0
    base_commit: str = ""
    candidate_files_touched: Tuple[str, ...] = ()
    elapsed_seconds: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "track": "A2",
            "f2p_total": self.f2p_total,
            "f2p_passed": self.f2p_passed,
            "p2p_total": self.p2p_total,
            "p2p_passed": self.p2p_passed,
            "base_commit": self.base_commit,
            "candidate_files_touched": list(self.candidate_files_touched),
            "elapsed_seconds": round(self.elapsed_seconds, 6),
        }


class _A2Evidence:
    """Diagnostic only: the existing suite gates still decide coverage and credit."""

    def __init__(self, f2p: Sequence[str], p2p: Sequence[str]) -> None:
        self.suites = {"f2p": dict.fromkeys(f2p, "NOT_RUN"), "p2p": dict.fromkeys(p2p, "NOT_RUN")}

    def render(self, report: VerificationReport) -> Dict[str, Any]:
        data = report.to_dict()
        stats = data["stats"]
        stats["selector_outcomes"] = self.suites
        for name, results in self.suites.items():
            # Existing full-suite passes retain their counts. On a failed suite,
            # count only positively identified passing selectors, never total - failures.
            if not stats[f"{name}_passed"]:
                stats[f"{name}_passed"] = sum(status == "PASS" for status in results.values())
        return data


@dataclass(frozen=True)
class A2Counterexample:
    reason: str
    failed_suite: str
    command: Tuple[str, ...]
    returncode: Optional[int]
    stdout_tail: str
    stderr_tail: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reason": self.reason,
            "failed_suite": self.failed_suite,
            "command": list(self.command),
            "returncode": self.returncode,
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
        }


@dataclass(frozen=True)
class A2GroundTruthResult:
    verified: bool
    base_f2p_failed: bool
    base_p2p_passed: bool
    gt_f2p_passed: bool
    gt_p2p_passed: bool
    reason: Optional[str] = None
    elapsed_seconds: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verified": self.verified,
            "base_f2p_failed": self.base_f2p_failed,
            "base_p2p_passed": self.base_p2p_passed,
            "gt_f2p_passed": self.gt_f2p_passed,
            "gt_p2p_passed": self.gt_p2p_passed,
            "reason": self.reason,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
        }


# ---- Unified Diff Parsing & Git C-Style Path Unescaping ----

def _unescape_git_c_path(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """Unescape a Git C-style quoted path (`"..."` with octal/standard escapes) or strip plain path."""
    s = raw.strip()
    if not s:
        return None, "Empty patch path"
    if not s.startswith('"'):
        return s, None
    if len(s) < 2 or not s.endswith('"'):
        return None, f"Malformed quoted patch path: {raw!r}"
    inner = s[1:-1]
    out_bytes = bytearray()
    i = 0
    n = len(inner)
    simple_esc = {
        "a": b"\a",
        "b": b"\b",
        "f": b"\f",
        "n": b"\n",
        "r": b"\r",
        "t": b"\t",
        "v": b"\v",
        "\\": b"\\",
        '"': b'"',
    }
    while i < n:
        ch = inner[i]
        if ch != "\\":
            out_bytes.extend(ch.encode("utf-8"))
            i += 1
            continue
        if i + 1 >= n:
            return None, f"Trailing backslash in quoted patch path: {raw!r}"
        nxt = inner[i + 1]
        if nxt in simple_esc:
            out_bytes.extend(simple_esc[nxt])
            i += 2
        elif "0" <= nxt <= "7":
            if i + 3 >= n or not all("0" <= c <= "7" for c in inner[i + 1 : i + 4]):
                return None, f"Malformed octal escape in quoted patch path: {raw!r}"
            val = int(inner[i + 1 : i + 4], 8)
            if val > 255:
                return None, f"Out-of-range octal escape in quoted patch path: {raw!r}"
            out_bytes.append(val)
            i += 4
        else:
            return None, f"Unsupported escape '\\{nxt}' in quoted patch path: {raw!r}"
    try:
        return out_bytes.decode("utf-8", errors="strict"), None
    except UnicodeDecodeError as exc:
        return None, f"Quoted patch path is not valid UTF-8: {exc}"


def _parse_diff_git_pair(rest: str) -> Tuple[Optional[Tuple[str, str]], Optional[str]]:
    """Parse `diff --git <left> <right>` supporting both unquoted and C-quoted paths."""
    s = rest.strip()
    tokens: List[str] = []
    i = 0
    n = len(s)
    while i < n:
        while i < n and s[i] == " ":
            i += 1
        if i >= n:
            break
        if s[i] == '"':
            j = i + 1
            while j < n:
                if s[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if s[j] == '"':
                    j += 1
                    break
                j += 1
            tokens.append(s[i:j])
            i = j
        else:
            j = i
            while j < n and s[j] != " ":
                j += 1
            tokens.append(s[i:j])
            i = j
    if len(tokens) == 2:
        p1, e1 = _unescape_git_c_path(tokens[0])
        if e1:
            return None, e1
        p2, e2 = _unescape_git_c_path(tokens[1])
        if e2:
            return None, e2
        assert p1 is not None and p2 is not None
        return (p1, p2), None
    # Unquoted paths containing spaces (e.g. `a/foo bar b/foo bar`): split cleanly on ` b/` boundary if unambiguous
    if s.startswith("a/") and " b/" in s:
        idx = s.find(" b/")
        left = s[:idx]
        right = s[idx + 1 :]
        if left.startswith("a/") and right.startswith("b/") and " b/" not in right:
            return (left, right), None
    return None, f"Ambiguous or unparseable `diff --git` header: {rest!r}"


def _normalize_patch_rel_path(raw: str, *, strip_ab_prefix: bool = True) -> Tuple[Optional[str], Optional[str]]:
    unesc, err = _unescape_git_c_path(raw)
    if err is not None or unesc is None:
        return None, err or "Empty path"
    if unesc == "/dev/null":
        return None, None
    p = unesc
    if strip_ab_prefix and (p.startswith("a/") or p.startswith("b/")):
        p = p[2:]
    return p, None


def _validate_rel_path_safe(rel: str) -> Optional[str]:
    if not rel or rel.startswith("/") or rel.startswith("\\") or "\x00" in rel:
        return f"Illegal absolute or null patch path: {rel!r}"
    if "\n" in rel or "\r" in rel:
        return f"Control character in patch path: {rel!r}"
    parts = rel.replace("\\", "/").split("/")
    if any(part in ("..", ".", "") for part in parts):
        return f"Path traversal or non-canonical segment in patch path: {rel!r}"
    if parts[0] == ".git":
        return f"Patch attempts to modify .git metadata: {rel!r}"
    return None


def _is_forbidden_path(rel_path: str, forbidden_paths: FrozenSet[str], allow_config_paths: FrozenSet[str]) -> Optional[str]:
    norm = rel_path.replace("\\", "/")
    if norm in forbidden_paths:
        return norm
    base = norm.rsplit("/", 1)[-1]
    if base in _PROTECTED_HARNESS_FILENAMES and norm not in allow_config_paths:
        return f"{norm} (protected harness/config file)"
    return None


def extract_patch_touched_paths(patch_text: str) -> Tuple[Optional[str], Tuple[str, ...]]:
    """Parse unified diff headers strictly and validate every touched path and mode for safety.

    Returns `(error_message_or_None, sorted_unique_touched_paths)`.
    """
    if not isinstance(patch_text, str) or not patch_text.strip():
        return "Patch is empty", ()
    if len(patch_text.encode("utf-8")) > _MAX_PATCH_BYTES:
        return f"Patch exceeds max size {_MAX_PATCH_BYTES} bytes", ()

    touched: Set[str] = set()
    has_diff_header = False
    has_effective_change = False
    in_hunk = False

    _FORBIDDEN_MODES = ("120000", "160000")

    for line in patch_text.splitlines():
        if line.startswith("@@ "):
            in_hunk = True
            has_effective_change = True
            continue
        if line.startswith("diff --git "):
            in_hunk = False
            has_diff_header = True
            pair, perr = _parse_diff_git_pair(line[len("diff --git ") :])
            if perr is not None or pair is None:
                return perr or "Invalid diff --git header", ()
            for tok in pair:
                norm, nerr = _normalize_patch_rel_path(tok, strip_ab_prefix=True)
                if nerr:
                    return nerr, ()
                if norm is not None:
                    err = _validate_rel_path_safe(norm)
                    if err:
                        return err, ()
                    touched.add(norm)
            continue

        if not in_hunk:
            # Check ALL file mode directives for forbidden symlink (120000) or submodule (160000) modes!
            for prefix in (
                "new file mode ",
                "old file mode ",
                "deleted file mode ",
                "old mode ",
                "new mode ",
            ):
                if line.startswith(prefix):
                    mode_tok = line[len(prefix) :].strip()
                    if mode_tok in _FORBIDDEN_MODES:
                        return f"Patch attempts forbidden mode {mode_tok} ({prefix.strip()})", ()
                    has_effective_change = True
            if line.startswith("index "):
                parts = line.split()
                if len(parts) >= 3 and parts[2] in _FORBIDDEN_MODES:
                    return f"Patch references forbidden git mode {parts[2]}", ()
            if line.startswith("GIT binary patch") or line.startswith("Binary files "):
                return "Binary patches are forbidden in Track A2 submissions", ()
            if line.startswith("--- ") or line.startswith("+++ "):
                has_diff_header = True
                raw_path = line[4:].split("\t", 1)[0].strip()
                norm, nerr = _normalize_patch_rel_path(raw_path, strip_ab_prefix=True)
                if nerr:
                    return nerr, ()
                if norm is not None:
                    err = _validate_rel_path_safe(norm)
                    if err:
                        return err, ()
                    touched.add(norm)
            elif (
                line.startswith("rename from ")
                or line.startswith("rename to ")
                or line.startswith("copy from ")
                or line.startswith("copy to ")
            ):
                has_effective_change = True
                raw_path = line.split(" ", 2)[2].strip()
                norm, nerr = _normalize_patch_rel_path(raw_path, strip_ab_prefix=False)
                if nerr:
                    return nerr, ()
                if norm is not None:
                    err = _validate_rel_path_safe(norm)
                    if err:
                        return err, ()
                    touched.add(norm)

    if not has_diff_header or not touched:
        return "Patch contains no valid unified diff file headers", ()
    if not has_effective_change:
        return "Patch contains headers but zero effective hunks or file operations", ()
    return None, tuple(sorted(touched))


def validate_unified_diff_patch(
    patch_text: str,
    *,
    forbidden_paths: FrozenSet[str] = frozenset(),
    allow_config_paths: FrozenSet[str] = frozenset(),
) -> Tuple[Optional[str], Tuple[str, ...]]:
    """Validate a candidate unified diff patch against safety & protected-file rules."""
    err, touched = extract_patch_touched_paths(patch_text)
    if err is not None:
        return err, ()
    violations = []
    for p in touched:
        bad = _is_forbidden_path(p, forbidden_paths, allow_config_paths)
        if bad is not None:
            violations.append(bad)
    if violations:
        return (
            f"Candidate patch illegally modifies protected/hidden file(s): {sorted(violations)}",
            touched,
        )
    return None, touched


def _extract_selector_files(selectors: Sequence[str], label: str) -> Tuple[str, ...]:
    """Validate test selectors (no flags, no duplicates) and extract protected file paths."""
    files: List[str] = []
    seen: Set[str] = set()
    for sel in selectors:
        if not isinstance(sel, str) or not sel or sel != sel.strip():
            raise ValueError(f"{label} contains invalid selector {sel!r}")
        if sel.startswith("-"):
            raise ValueError(f"{label} selector {sel!r} must not start with '-' (option injection forbidden)")
        if sel in seen:
            raise ValueError(f"{label} contains duplicate test selector {sel!r}")
        seen.add(sel)
        fpath = sel.split("::", 1)[0].replace("\\", "/")
        err = _validate_rel_path_safe(fpath)
        if err is not None:
            raise ValueError(f"{label} selector {sel!r} references unsafe path: {err}")
        files.append(fpath)
    return tuple(sorted(set(files)))


def load_a2_task(task_dir: Union[str, Path]) -> A2TaskBundle:
    """Load and strictly validate a Track A2 task bundle, freezing patch bytes once."""
    tdir = Path(task_dir).resolve()
    meta_path = tdir / "task.json"
    if not meta_path.is_file():
        raise FileNotFoundError(f"A2 task metadata not found: {meta_path}")
    meta = parse_json_str(meta_path.read_text(encoding="utf-8"))

    task_id = meta.get("id")
    if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
        raise ValueError(f"Invalid A2 task id: {task_id!r}")
    if meta.get("track") != "A2":
        raise ValueError(f"Expected track='A2' in {meta_path}, got {meta.get('track')!r}")
    origin_date = meta.get("origin_date")
    parse_strict_iso_date(origin_date, f"{meta_path}:origin_date")
    family = meta.get("family")
    if not isinstance(family, str) or not family or family != family.strip():
        raise ValueError(f"Invalid family in {meta_path}: {family!r}")
    tier = meta.get("tier", 3)
    if not isinstance(tier, int) or isinstance(tier, bool) or not (1 <= tier <= 3):
        raise ValueError(f"Invalid tier in {meta_path}: {tier!r}")
    quadrant = meta.get("quadrant", "system_tools_lang")
    if not isinstance(quadrant, str) or not quadrant or quadrant != quadrant.strip():
        raise ValueError(f"Invalid quadrant in {meta_path}: {quadrant!r}")
    raw_caps = meta.get("capabilities", [])
    if not isinstance(raw_caps, list) or not all(isinstance(c, str) and c for c in raw_caps):
        raise ValueError(f"Invalid capabilities in {meta_path}")

    base_commit = meta.get("base_commit")
    if not isinstance(base_commit, str) or not _SHA40_RE.fullmatch(base_commit):
        raise ValueError(f"A2 task must pin a full 40-char hex commit SHA for base_commit, got {base_commit!r}")
    base_commit = base_commit.lower()

    repo_path = _resolve_contained(tdir, meta.get("repo_path", "repo"), "repo_path")
    if not repo_path.is_dir():
        raise FileNotFoundError(f"A2 repo_path not found: {repo_path}")

    test_patch_path = _resolve_contained(tdir, meta.get("test_patch_file", "test.patch"), "test_patch_file")
    gt_patch_path = _resolve_contained(
        tdir, meta.get("ground_truth_patch_file", "ground_truth.patch"), "ground_truth_patch_file"
    )
    prompt_path = _resolve_contained(tdir, meta.get("prompt_file", "prompt.md"), "prompt_file")
    for p, lbl in (
        (test_patch_path, "test_patch_file"),
        (gt_patch_path, "ground_truth_patch_file"),
        (prompt_path, "prompt_file"),
    ):
        if not p.is_file():
            raise FileNotFoundError(f"A2 {lbl} not found: {p}")

    # Enforce strict disjointness between public prompt and private files!
    for priv_p, priv_lbl in (
        (test_patch_path, "test_patch_file"),
        (gt_patch_path, "ground_truth_patch_file"),
        (meta_path, "task.json"),
    ):
        if _same_file_safe(prompt_path, priv_p):
            raise ValueError(f"A2 public prompt_file aliases private {priv_lbl}")
    if _paths_overlap(prompt_path, repo_path):
        raise ValueError("A2 prompt_file must not reside inside private repo_path")

    raw_cmd = meta.get("test_command", ["pytest", "-q"])
    if not isinstance(raw_cmd, list) or not raw_cmd or not all(isinstance(x, str) and x for x in raw_cmd):
        raise ValueError(f"Invalid test_command in {meta_path}")
    f2p = meta.get("f2p_tests")
    p2p = meta.get("p2p_tests", [])
    if not isinstance(f2p, list) or not f2p:
        raise ValueError(f"A2 task requires non-empty string list f2p_tests in {meta_path}")
    if not isinstance(p2p, list):
        raise ValueError(f"p2p_tests in {meta_path} must be list of non-empty strings")

    f2p_files = _extract_selector_files(f2p, f"{meta_path}:f2p_tests")
    p2p_files = _extract_selector_files(p2p, f"{meta_path}:p2p_tests")
    overlap_sel = set(f2p) & set(p2p)
    if overlap_sel:
        raise ValueError(f"f2p_tests and p2p_tests overlap in {meta_path}: {sorted(overlap_sel)}")

    # Read & freeze test_patch and ground_truth_patch ONCE (eliminates TOCTOU)
    tp_text, tp_read_err = _read_bounded_utf8_strict(test_patch_path, _MAX_PATCH_BYTES, "test_patch")
    if tp_read_err is not None or tp_text is None:
        raise ValueError(f"Failed to load hidden test_patch {test_patch_path}: {tp_read_err}")
    tp_err, tp_files = extract_patch_touched_paths(tp_text)
    if tp_err is not None:
        raise ValueError(f"Invalid hidden test_patch {test_patch_path}: {tp_err}")

    gt_text, gt_read_err = _read_bounded_utf8_strict(gt_patch_path, _MAX_PATCH_BYTES, "ground_truth_patch")
    if gt_read_err is not None or gt_text is None:
        raise ValueError(f"Failed to load ground_truth_patch {gt_patch_path}: {gt_read_err}")

    extra_forb = meta.get("forbidden_candidate_paths", [])
    if not isinstance(extra_forb, list) or not all(isinstance(x, str) and x for x in extra_forb):
        raise ValueError(f"forbidden_candidate_paths in {meta_path} must be list of strings")
    allow_cfg = meta.get("allow_candidate_config_paths", [])
    if not isinstance(allow_cfg, list) or not all(isinstance(x, str) and x for x in allow_cfg):
        raise ValueError(f"allow_candidate_config_paths in {meta_path} must be list of strings")

    # Protect ALL hidden test_patch files + ALL base F2P & P2P test files + explicit forbidden paths!
    forbidden = frozenset(set(tp_files) | set(f2p_files) | set(p2p_files) | set(extra_forb))

    bud_raw = meta.get("budget", {})
    if not isinstance(bud_raw, dict):
        raise ValueError(f"budget in {meta_path} must be object")
    budget = A2Budget(
        test_deadline_seconds=bud_raw.get("test_deadline_seconds", 120.0),
        max_wall_seconds=bud_raw.get("max_wall_seconds", 300.0),
    )

    return A2TaskBundle(
        task_dir=tdir,
        task_id=task_id,
        origin_date=origin_date,
        family=family,
        tier=tier,
        quadrant=quadrant,
        capabilities=tuple(raw_caps),
        repo_path=repo_path,
        base_commit=base_commit,
        test_command=tuple(raw_cmd),
        f2p_tests=tuple(f2p),
        p2p_tests=tuple(p2p),
        test_patch_path=test_patch_path,
        ground_truth_patch_path=gt_patch_path,
        prompt_path=prompt_path,
        test_patch_text=tp_text,
        ground_truth_patch_text=gt_text,
        forbidden_candidate_paths=forbidden,
        allow_candidate_config_paths=frozenset(allow_cfg),
        budget=budget,
        raw_meta=meta,
    )


def compute_a2_base_tree_oid(repo_path: Path, base_commit: str, *, timeout: float = 10.0) -> str:
    """Return the tree OID from the commit header for a full pinned Git OID."""
    if not isinstance(base_commit, str) or not _SHA40_RE.fullmatch(base_commit):
        raise ValueError(f"Pinned base_commit {base_commit!r} does not exist in {repo_path}")
    # Request a commit, not arbitrary object contents. Git checks the type
    # (and peels tags to commits as ^{commit} did). Read bytes because commit
    # messages need not be UTF-8.
    commit = subprocess.run(
        ["git", "-C", str(repo_path), "cat-file", "commit", base_commit],
        capture_output=True,
        env=_isolated_git_env(),
        timeout=timeout,
    )
    if commit.returncode != 0:
        raise ValueError(f"Pinned base_commit {base_commit!r} does not exist in {repo_path}")
    header = commit.stdout.partition(b"\n")[0]
    if not re.fullmatch(rb"tree [0-9a-fA-F]{40}", header):
        raise ValueError(f"Failed to resolve tree OID for {base_commit!r} in {repo_path}")
    return header[5:].decode("ascii").lower()


def _extract_base_commit_to_dir(
    repo_path: Path,
    base_commit: str,
    dest_dir: Path,
    *,
    checker_deadline: Optional[float] = None,
) -> Dict[str, str]:
    """Materialize ONLY the exact `base_commit` tree directly from Git objects (`ls-tree` + `cat-file`).

    Immune to `.gitattributes` `export-ignore`/`export-subst` and host Git config.
    Rejects symlinks (`120000`), submodules (`160000`), and unsafe paths.
    Returns `{rel_posix_path: sha256_hex}` inventory of materialized files.
    """
    t_rem = _remaining_timeout(checker_deadline, 15.0)
    if t_rem is None:
        raise TimeoutError("Checker wall-clock budget expired before base extraction")

    dest_dir.mkdir(parents=True, exist_ok=True)
    env = _isolated_git_env()
    # Verify exact commit exists
    compute_a2_base_tree_oid(repo_path, base_commit, timeout=t_rem)

    t_rem = _remaining_timeout(checker_deadline, 15.0)
    if t_rem is None:
        raise TimeoutError("Checker wall-clock budget expired during ls-tree")

    ls = subprocess.run(
        ["git", "-C", str(repo_path), "ls-tree", "-r", "-z", base_commit],
        capture_output=True,
        env=env,
        timeout=t_rem,
    )
    if ls.returncode != 0:
        raise RuntimeError(f"git ls-tree failed for {base_commit}: {ls.stderr.decode('utf-8', 'replace')}")

    entries: List[Tuple[str, str, str]] = []  # (mode, oid, rel_path)
    for raw_rec in ls.stdout.split(b"\x00"):
        if not raw_rec:
            continue
        meta_b, sep, path_b = raw_rec.partition(b"\t")
        if not sep:
            raise RuntimeError(f"Malformed git ls-tree record: {raw_rec!r}")
        meta_parts = meta_b.decode("ascii").split()
        if len(meta_parts) != 3:
            raise RuntimeError(f"Malformed git ls-tree metadata: {meta_b!r}")
        mode, obj_type, oid = meta_parts
        rel = path_b.decode("utf-8", errors="strict")
        err = _validate_rel_path_safe(rel)
        if err is not None:
            raise RuntimeError(f"Unsafe path in git tree {base_commit}: {err}")
        if mode not in ("100644", "100755") or obj_type != "blob":
            raise RuntimeError(
                f"Unsupported non-regular git tree entry {rel!r} (mode={mode}, type={obj_type}); "
                f"symlinks (120000) and submodules (160000) are rejected"
            )
        entries.append((mode, oid, rel))

    # One Git process per tree. Spool the binary stream so neither pipe backpressure
    # nor keeping the entire uncompressed repository in RAM affects the checker.
    file_hashes: Dict[str, str] = {}
    root = dest_dir.resolve()
    t_rem = _remaining_timeout(checker_deadline, 60.0)
    if t_rem is None:
        raise TimeoutError("Checker wall-clock budget expired before blob extraction")
    with tempfile.TemporaryFile() as blobs:
        batch = subprocess.run(
            ["git", "-C", str(repo_path), "cat-file", "--batch"],
            input=b"".join(oid.encode("ascii") + b"\n" for _, oid, _ in entries),
            stdout=blobs, stderr=subprocess.PIPE, env=env, timeout=t_rem,
        )
        if batch.returncode:
            raise RuntimeError(f"git cat-file --batch failed: {batch.stderr.decode('utf-8', 'replace')}")
        blobs.seek(0)
        for mode, oid, rel in entries:
            if checker_deadline is not None and time.monotonic() >= checker_deadline:
                raise TimeoutError("Checker wall-clock budget expired during blob extraction")
            header = re.fullmatch(rb"([0-9a-f]{40}) blob ([0-9]+)\n", blobs.readline(128))
            if not header or header[1].decode("ascii") != oid:
                raise RuntimeError(f"Missing or unexpected git blob for {rel!r}: expected {oid}")
            size = int(header[2])
            data = blobs.read(size)
            if len(data) != size or blobs.read(1) != b"\n":
                raise RuntimeError(f"Truncated git blob {oid} for {rel!r}")
            target = (root / rel).resolve()
            target.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if mode == "100755":
                target.chmod(0o755)
            file_hashes[rel] = _sha256_bytes(data)
        if blobs.read(1):
            raise RuntimeError("Unexpected trailing data from git cat-file --batch")

    return file_hashes


def export_a2_task(task_dir: Union[str, Path], out_dir: Union[str, Path]) -> Dict[str, Any]:
    """Export leak-free Track A2 public package: exact `base_commit` workspace + `prompt.md` + signed manifest."""
    bundle = load_a2_task(task_dir)
    out_root = Path(out_dir).resolve()
    dest_raw = out_root / bundle.task_id
    if dest_raw.is_symlink():
        raise ValueError(f"Refusing to export into symlinked destination {dest_raw}")
    dest = dest_raw.resolve()
    try:
        dest.relative_to(out_root)
    except ValueError as exc:
        raise ValueError(f"Export destination {dest} escapes {out_root}") from exc
    if _paths_overlap(dest, bundle.task_dir):
        raise ValueError(f"Export destination {dest} overlaps private task directory {bundle.task_dir}")
    if dest.exists() and any(dest.iterdir()):
        raise FileExistsError(f"Export destination {dest} is non-empty")

    base_tree_oid = compute_a2_base_tree_oid(bundle.repo_path, bundle.base_commit)

    out_root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".slb_export_a2_{bundle.task_id}_", dir=str(out_root)))
    try:
        ws_dir = staging / "workspace"
        ws_hashes = _extract_base_commit_to_dir(bundle.repo_path, bundle.base_commit, ws_dir)
        # Initialize a clean single-commit local repo using `git add -f -A` so tracked gitignored files stay!
        git_env = _isolated_git_env(git_dir=ws_dir / ".git", work_tree=ws_dir)
        subprocess.run(["git", "init", "-q", str(ws_dir)], check=True, env=_isolated_git_env(), timeout=10)
        subprocess.run(["git", "add", "-f", "-A"], check=True, cwd=str(ws_dir), env=git_env, timeout=10)
        subprocess.run(
            ["git", "commit", "-q", "--allow-empty", "-m", f"base snapshot {bundle.base_commit[:12]}"],
            check=True,
            cwd=str(ws_dir),
            env=git_env,
            timeout=10,
        )

        (staging / "prompt.md").write_text(bundle.prompt_path.read_text(encoding="utf-8"), encoding="utf-8")
        pub_meta = {
            "id": bundle.task_id,
            "track": "A2",
            "origin_date": bundle.origin_date,
            "family": bundle.family,
            "tier": bundle.tier,
            "quadrant": bundle.quadrant,
            "capabilities": list(bundle.capabilities),
            "base_commit": bundle.base_commit,
            "base_tree_oid": base_tree_oid,
            "public_deadlines": {
                "test_deadline_seconds": bundle.budget.test_deadline_seconds,
            },
            "files": {
                "prompt": "prompt.md",
                "workspace": "workspace",
            },
        }
        (staging / "task_public.json").write_text(
            json.dumps(pub_meta, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8"
        )
        checksums: Dict[str, str] = {
            "task_public.json": _sha256_file(staging / "task_public.json"),
            "prompt.md": _sha256_file(staging / "prompt.md"),
        }
        for rel, h in sorted(ws_hashes.items()):
            checksums[f"workspace/{rel}"] = h

        manifest = {
            "task_id": bundle.task_id,
            "track": "A2",
            "origin_date": bundle.origin_date,
            "base_commit": bundle.base_commit,
            "base_tree_oid": base_tree_oid,
            "export_dir": ".",
            "checksums_sha256": checksums,
        }
        (staging / "export_manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8"
        )
        if dest.exists():
            dest.rmdir()
        staging.rename(dest)
        return {**manifest, "export_dir": str(dest)}
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _is_pytest_command(base_cmd: Sequence[str]) -> bool:
    if not base_cmd:
        return False
    if base_cmd[0] == "pytest":
        return True
    return len(base_cmd) >= 3 and base_cmd[1] == "-m" and base_cmd[2] == "pytest"


def _is_node_test_command(base_cmd: Sequence[str]) -> bool:
    return bool(base_cmd) and base_cmd[0] == "node" and "--test" in base_cmd[1:]


def _is_cargo_test_command(base_cmd: Sequence[str]) -> bool:
    return len(base_cmd) >= 2 and base_cmd[0] == "cargo" and base_cmd[1] == "test"


def _is_rustc_test_command(base_cmd: Sequence[str]) -> bool:
    return (
        len(base_cmd) >= 3
        and base_cmd[0] in ("python", "python3")
        and base_cmd[1] == "-m"
        and base_cmd[2] == "slb.track_a.rustc_test"
    )


def _is_go_test_command(base_cmd: Sequence[str]) -> bool:
    return len(base_cmd) >= 2 and base_cmd[0] == "go" and base_cmd[1] == "test"


def _is_supported_test_command(cmd: Sequence[str]) -> bool:
    return (
        _is_pytest_command(cmd) or _is_node_test_command(cmd) or _is_cargo_test_command(cmd)
        or _is_rustc_test_command(cmd) or _is_go_test_command(cmd)
    )


def _split_selector(selector: str) -> Tuple[str, Optional[str]]:
    if "::" not in selector:
        return selector.replace("\\", "/"), None
    fpath, name = selector.split("::", 1)
    return fpath.replace("\\", "/"), name


def _resolve_test_cmd(
    base_cmd: Sequence[str],
    tests: Sequence[str],
    *,
    junit_xml_path: Optional[Path] = None,
    python_executable: Optional[str] = None,
) -> List[str]:
    py = python_executable or sys.executable
    cmd = list(base_cmd)
    if cmd and cmd[0] == "pytest":
        cmd = [py, "-m", "pytest", *cmd[1:]]
    elif cmd and (cmd[0] in ("python", "python3") or (python_executable and _is_pytest_command(base_cmd))):
        cmd = [py, *cmd[1:]]
    if _is_pytest_command(base_cmd):
        if junit_xml_path is not None:
            cmd.extend([
                "-o", "addopts=", "-o", "junit_family=xunit1", "-p", "no:cacheprovider",
                f"--junitxml={junit_xml_path}",
            ])
        return cmd + list(tests)
    if _is_node_test_command(base_cmd):
        files: List[str] = []
        names: List[str] = []
        for sel in tests:
            fpath, name = _split_selector(sel)
            if fpath not in files:
                files.append(fpath)
            if name is not None:
                names.append(name)
        if junit_xml_path is not None:
            cmd.extend(["--test-reporter=junit", f"--test-reporter-destination={junit_xml_path}"])
        if names:
            pattern = "^(?:" + "|".join(re.escape(n) for n in names) + ")$"
            cmd.append(f"--test-name-pattern={pattern}")
        return cmd + files
    if _is_cargo_test_command(base_cmd):
        if "--offline" not in cmd:
            cmd.append("--offline")
        files: List[str] = []
        names: List[str] = []
        for sel in tests:
            fpath, name = _split_selector(sel)
            if fpath not in files:
                files.append(fpath)
            if name is not None:
                names.append(name)
        if len(files) == 1 and files[0].startswith("tests/") and files[0].endswith(".rs"):
            cmd.extend(["--test", Path(files[0]).stem])
        if names:
            cmd.append("--")
            cmd.extend(names)
            cmd.append("--exact")
        return cmd
    if _is_go_test_command(base_cmd):
        pkgs: List[str] = []
        names: List[str] = []
        for sel in tests:
            fpath, name = _split_selector(sel)
            pkg = fpath if not fpath.endswith(".go") else str(Path(fpath).parent)
            if pkg in ("", "."):
                pkg = "."
            elif not pkg.startswith("./"):
                pkg = f"./{pkg}"
            if pkg not in pkgs:
                pkgs.append(pkg)
            if name is not None:
                names.append(name)
        if "-v" not in cmd:
            cmd.append("-v")
        if "-count=1" not in cmd:
            cmd.append("-count=1")
        if names:
            pattern = "^(?:" + "|".join(re.escape(n) for n in names) + ")$"
            cmd.extend(["-run", pattern])
        return cmd + pkgs
    return cmd + list(tests)


def _verify_cargo_test_output(
    stdout: str, expected_selectors: Sequence[str]
) -> Tuple[Literal["VERIFIED_PASS", "INCOMPLETE"], str]:
    passed: Set[str] = set()
    seen_passed = 0
    summary_passed = 0
    for line in stdout.splitlines():
        m = re.match(r"^\s*test\s+(.+?)\s+\.\.\.\s+(ok|ignored|FAILED)\b", line)
        if m:
            if m.group(2) != "ok":
                return "INCOMPLETE", f"Rust test {m.group(1)!r} did not pass ({m.group(2)})"
            seen_passed += 1
            passed.add(m.group(1))
        summary = re.match(r"^test result: ok\. (\d{1,10}) passed;", line)
        if summary:
            summary_passed += int(summary.group(1))
    if not seen_passed or summary_passed != seen_passed:
        return "INCOMPLETE", "Rust runner did not record a complete passing test summary"
    missing = [
        sel for sel in expected_selectors if (fn := _split_selector(sel)[1]) is not None and fn not in passed
    ]
    if missing:
        return "INCOMPLETE", f"Cargo test output missing passed test(s): {missing!r}"
    if len(passed) < len(expected_selectors):
        return "INCOMPLETE", f"Cargo ran only {len(passed)} passed test(s), expected at least {len(expected_selectors)}"
    return "VERIFIED_PASS", f"Verified {len(passed)} passed cargo test(s)"


def _verify_cargo_test_failure(
    stdout: str, expected_selectors: Sequence[str]
) -> Tuple[Literal["VERIFIED_FAIL", "INCOMPLETE"], str]:
    executed: Set[str] = set()
    failed: Set[str] = set()
    for line in stdout.splitlines():
        m = re.match(r"^\s*test\s+(\S+)\s+\.\.\.\s+(ok|FAILED)\s*$", line)
        if m:
            executed.add(m.group(1))
            if m.group(2) == "FAILED":
                failed.add(m.group(1))
    expected_names = [fn for sel in expected_selectors if (fn := _split_selector(sel)[1]) is not None]
    if not failed:
        return "INCOMPLETE", "Rust test runner exited non-zero without recording any FAILED test"
    if expected_names and not any(fn in failed for fn in expected_names):
        return "INCOMPLETE", f"Expected Rust test(s) {expected_names!r} did not fail (executed={sorted(executed)})"
    return "VERIFIED_FAIL", f"Verified {len(failed)} failed Rust test(s) out of {len(executed)} executed"


def _verify_go_test_output(
    stdout: str, expected_selectors: Sequence[str]
) -> Tuple[Literal["VERIFIED_PASS", "INCOMPLETE"], str]:
    passed: Set[str] = set()
    for line in stdout.splitlines():
        m = re.match(r"^\s*---\s+(PASS|FAIL|SKIP):\s+(\S+)\s+\(", line)
        if m:
            if m.group(1) != "PASS":
                return "INCOMPLETE", f"Go test {m.group(2)!r} did not pass ({m.group(1)})"
            passed.add(m.group(2))
    missing = [
        sel for sel in expected_selectors
        if (fn := _selector_expected_func_name(sel)) is not None and fn not in passed
    ]
    if missing:
        return "INCOMPLETE", f"Go test output missing passed test(s): {missing!r}"
    if len(passed) < len(expected_selectors):
        return "INCOMPLETE", f"Go ran only {len(passed)} passed test(s), expected at least {len(expected_selectors)}"
    return "VERIFIED_PASS", f"Verified {len(passed)} passed go test(s)"


def _verify_go_test_failure(
    stdout: str,
    stderr: str,
    expected_selectors: Sequence[str],
    *,
    require_explicit_fail: bool = False,
) -> Tuple[Literal["VERIFIED_FAIL", "INCOMPLETE"], str]:
    started: Set[str] = set()
    passed: Set[str] = set()
    failed: Set[str] = set()
    skipped: Set[str] = set()
    for line in stdout.splitlines():
        m_run = re.match(r"^\s*===\s+RUN\s+(\S+)\s*$", line)
        if m_run:
            started.add(m_run.group(1))
            continue
        m_res = re.match(r"^\s*---\s+(PASS|FAIL|SKIP):\s+(\S+)\s+\(", line)
        if m_res:
            kind, name = m_res.group(1), m_res.group(2)
            if kind == "PASS":
                passed.add(name)
            elif kind == "FAIL":
                failed.add(name)
            elif kind == "SKIP":
                skipped.add(name)
    combined = stdout + "\n" + stderr
    if "panic:" in combined:
        if require_explicit_fail:
            return "INCOMPLETE", "Go test output contained a runtime panic under strict body-failure verification"
        for name in started:
            if name not in passed and name not in skipped:
                failed.add(name)
    expected_names = [fn for sel in expected_selectors if (fn := _selector_expected_func_name(sel)) is not None]
    if not failed:
        return "INCOMPLETE", "Go test runner exited non-zero without recording any failed test"
    if expected_names and not any(fn in failed for fn in expected_names):
        return (
            "INCOMPLETE",
            f"Expected Go test(s) {expected_names!r} did not fail (started={sorted(started)}, failed={sorted(failed)})",
        )
    sample = ", ".join(sorted(failed)[:6])
    return (
        "VERIFIED_FAIL",
        f"Verified {len(failed)} failed go test(s) [{sample}] out of {len(started | passed | failed)} executed",
    )


def _selector_expected_func_name(selector: str) -> Optional[str]:
    if "::" not in selector:
        return None
    return selector.rsplit("::", 1)[-1]


_MAX_JUNIT_XML_BYTES = 2 * 1024 * 1024


def _verify_junit_xml(
    xml_path: Path, expected_selectors: Sequence[str], *, workspace: Optional[Path] = None,
    node: bool = False,
    require_failure_not_error: bool = False,
    selector_outcomes: Optional[Dict[str, str]] = None,
) -> Tuple[Literal["VERIFIED_PASS", "VERIFIED_FAIL", "INCOMPLETE"], int, int, str]:
    """Safely read JUnit XML and require actual testcases, not runner/file placeholders."""
    # O_NONBLOCK lets us reject a FIFO written instead of the report without blocking on open.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(xml_path), flags)
    except OSError:
        return "INCOMPLETE", 0, 0, "Test runner did not emit a valid regular JUnit XML report"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return "INCOMPLETE", 0, 0, "JUnit XML path is not a regular file"
        if st.st_size > _MAX_JUNIT_XML_BYTES:
            return (
                "INCOMPLETE",
                0,
                0,
                f"JUnit XML report exceeds maximum allowed size ({st.st_size} > {_MAX_JUNIT_XML_BYTES} bytes)",
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw_xml = fh.read(_MAX_JUNIT_XML_BYTES + 1)
        if len(raw_xml) > _MAX_JUNIT_XML_BYTES:
            return "INCOMPLETE", 0, 0, "JUnit XML report exceeded bounded read size"
    except OSError as exc:
        return "INCOMPLETE", 0, 0, f"Failed reading JUnit XML report: {exc}"
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        root = ET.fromstring(raw_xml)
    except Exception as exc:
        return "INCOMPLETE", 0, 0, f"Malformed JUnit XML report: {exc}"

    if root.tag not in ("testsuite", "testsuites"):
        return "INCOMPLETE", 0, 0, "Invalid JUnit XML root element"

    def relative_file(value: str) -> str:
        path = Path(value)
        if workspace is not None and path.is_absolute() and path.is_relative_to(workspace):
            path = path.relative_to(workspace)
        return path.as_posix()

    testcases = []
    for tc in root.iter("testcase"):
        name = tc.get("name", "")
        file = relative_file(tc.get("file", ""))
        # Node's process isolation can emit an apparently passing testcase named after
        # the test file even when no tests ran (including a premature exit(0)).
        if node and relative_file(name) == file:
            continue
        if not name or (workspace is not None and not tc.get("file")):
            continue
        testcases.append((tc, file, name))

    total_run = len(testcases)
    failed_only = {tc for tc, _, _ in testcases if tc.find("failure") is not None}
    errored = {tc for tc, _, _ in testcases if tc.find("error") is not None}
    failed = failed_only | errored
    skipped = {tc for tc, _, _ in testcases if tc.find("skipped") is not None}
    if total_run < len(expected_selectors) or not total_run:
        return (
            "INCOMPLETE", total_run, len(failed),
            f"Only {total_run} test(s) executed in JUnit XML, expected at least {max(1, len(expected_selectors))}",
        )
    selected = set()
    for selector in expected_selectors:
        file, name = _split_selector(selector)
        cls = None
        if not node and name is not None and "::" in name:
            *classes, name = name.split("::")
            cls = "." + ".".join(classes)
        matches = {
            tc for tc, actual_file, actual_name in testcases
            if (workspace is None or actual_file == relative_file(file))
            and (cls is None or tc.get("classname", "").endswith(cls))
            and (name is None or actual_name == name or (not node and actual_name.startswith(f"{name}[")))
        }
        if not matches - skipped:
            return (
                "INCOMPLETE", total_run, len(failed),
                f"Expected test case {selector!r} missing or skipped in JUnit XML",
            )
        if selector_outcomes is not None:
            if matches & errored:
                selector_outcomes[selector] = "ERROR"
            elif matches & failed_only:
                selector_outcomes[selector] = "FAIL"
            elif not matches & skipped:
                selector_outcomes[selector] = "PASS"
        selected.update(matches)
    if require_failure_not_error:
        body_failed = {
            tc for tc in failed_only
            if not (
                node
                and (f_el := tc.find("failure")) is not None
                and (
                    (f_el.get("type") or "").casefold() in ("hookfailed", "hook", "before", "after", "test_hook")
                    or (f_el.get("message") or "").casefold().startswith(("failed running ", "before hook", "after hook"))
                )
            )
        }
        if selected & errored:
            return (
                "INCOMPLETE", total_run, len(selected & errored),
                "JUnit XML recorded setup/teardown <error> on selected testcase",
            )
        if selected & body_failed:
            return (
                "VERIFIED_FAIL", total_run, len(body_failed),
                f"JUnit XML recorded {len(body_failed)} failed test(s) out of {total_run}",
            )
        if selected & (failed_only - body_failed):
            return (
                "INCOMPLETE", total_run, len(selected & (failed_only - body_failed)),
                "JUnit XML recorded hook/setup failure without a test-body failure",
            )
    elif selected & failed:
        return "VERIFIED_FAIL", total_run, len(failed), f"JUnit XML recorded {len(failed)} failed test(s) out of {total_run}"
    if failed or skipped:
        return (
            "INCOMPLETE", total_run, len(failed),
            f"JUnit XML recorded {len(failed)} unexpected failures and {len(skipped)} skips; cannot satisfy PASS",
        )
    return "VERIFIED_PASS", total_run, 0, f"Verified {total_run} passed testcase(s) in JUnit XML"


def _native_failure_evidence(stdout: str, tests: Sequence[str], *, go: bool) -> Dict[str, str]:
    """Map a complete single-target native run, ignoring Rust's captured failure bodies."""
    pairs = [_split_selector(test) for test in tests]
    names = {name for _, name in pairs}
    if None in names or len(names) != len(tests) or len({path for path, _ in pairs}) != 1:
        return {}
    if go:
        starts = re.findall(r"^=== RUN\s+(\S+)$", stdout, re.M)
        rows = re.findall(r"^--- (PASS|FAIL|SKIP): (\S+) \([0-9.]+s\)$", stdout, re.M)
        if (len(starts) != len(tests) or set(starts) != names
                or not re.search(r"^FAIL\nFAIL\s+\S+\s+[0-9.]+s\nFAIL\s*\Z", stdout, re.M)):
            return {}
        outcomes = {name: status for status, name in rows}
    else:
        head, _, _ = stdout.partition("\nfailures:")
        rows = re.findall(r"^test (\S+) \.\.\. (ok|FAILED|ignored)$", head, re.M)
        summary = re.findall(
            r"^test result: FAILED\. (\d{1,10}) passed; (\d{1,10}) failed; (\d{1,10}) ignored;", stdout, re.M,
        )
        statuses = {"ok": "PASS", "FAILED": "FAIL", "ignored": "SKIP"}
        outcomes = {name: statuses[status] for name, status in rows}
        counts = tuple(str(list(outcomes.values()).count(status)) for status in statuses.values())
        if summary != [counts] or re.findall(r"^running (\d+) tests?$", head, re.M) != [str(len(tests))]:
            return {}
    if len(rows) != len(tests) or outcomes.keys() != names or "FAIL" not in outcomes.values():
        return {}
    return {test: outcomes[name] for test, (_, name) in zip(tests, pairs)}


class _BoundedTailReader(threading.Thread):
    """Stream pipe into a bounded tail byte buffer so verbose child output cannot exhaust host RAM."""

    def __init__(self, stream: Any, max_bytes: int = _MAX_CAPTURE_BYTES) -> None:
        super().__init__(daemon=True)
        self.stream = stream
        self.max_bytes = max_bytes
        self._buf = bytearray()
        self.complete = False

    def run(self) -> None:
        truncated = False
        try:
            while True:
                chunk = self.stream.read(8192)
                if not chunk:
                    self.complete = not truncated
                    break
                self._buf.extend(chunk)
                if len(self._buf) > self.max_bytes:
                    truncated = True
                    del self._buf[: len(self._buf) - self.max_bytes]
        except Exception:
            pass
        finally:
            try:
                self.stream.close()
            except Exception:
                pass

    def text_tail(self, max_chars: int = 2000) -> str:
        return bytes(self._buf).decode("utf-8", errors="replace")[-max_chars:]


def _kill_process_group_safe(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _run_test_suite_bounded(
    ws_dir: Path,
    base_cmd: Sequence[str],
    tests: Sequence[str],
    *,
    test_deadline_seconds: float,
    checker_deadline: float,
    sandbox_cfg: Optional[SandboxConfig] = None,
    require_failure_not_error: bool = False,
    selector_outcomes: Optional[Dict[str, str]] = None,
) -> Tuple[
    Literal["PASS", "FAIL", "RUNNER_INCOMPLETE", "CANDIDATE_TIMEOUT", "CHECKER_TIMEOUT", "INFRA_ERROR"],
    Optional[int],
    str,
    str,
    str,
]:
    """Run test suite with bounded streaming I/O, host-side JUnit verification, and strict deadline attribution."""
    now = time.monotonic()
    if now >= checker_deadline:
        return "CHECKER_TIMEOUT", None, "", "Checker wall-clock budget expired before test run", "checker_deadline"

    active_sb = sandbox_cfg or SandboxConfig(mode="local")
    docker = active_sb.mode == "docker"
    use_node = _is_node_test_command(base_cmd)
    use_junit = _is_pytest_command(base_cmd) or use_node
    use_rustc = _is_rustc_test_command(base_cmd)
    use_rust = _is_cargo_test_command(base_cmd) or use_rustc
    use_go = _is_go_test_command(base_cmd)
    if docker and not active_sb.network_none:
        return "INFRA_ERROR", None, "", "Track A2 Docker requires --network=none", "sandbox_error"
    if docker and not _is_supported_test_command(base_cmd):
        return "INFRA_ERROR", None, "", "Unsupported Track A2 Docker test command", "sandbox_error"

    junit_dir: Optional[Path] = None
    container_name: Optional[str] = None
    proc: Optional[subprocess.Popen[bytes]] = None
    out_reader: Optional[_BoundedTailReader] = None
    err_reader: Optional[_BoundedTailReader] = None
    try:
        try:
            if use_junit:
                staging_root = resolve_docker_staging_root(active_sb) if docker else None
                junit_dir = Path(tempfile.mkdtemp(prefix="slb_a2_junit_", dir=staging_root))
            junit_xml = junit_dir / "junit.xml" if junit_dir is not None else None
            if docker:
                # Keep git executable bits for upstream scripts while granting the container UID read access.
                ws_dir.chmod(0o755)
                for root_p, dirs, files in os.walk(ws_dir):
                    for name in dirs:
                        path = Path(root_p) / name
                        if not path.is_symlink():
                            path.chmod(0o755)
                    for name in files:
                        path = Path(root_p) / name
                        if not path.is_symlink():
                            path.chmod(0o755 if path.stat().st_mode & stat.S_IXUSR else 0o644)
                if junit_dir is not None:
                    junit_dir.chmod(0o777)  # Only this per-suite directory is writable by the container UID.
                container_junit = Path("/slb_junit/junit.xml") if use_junit else None
                inner_cmd = _resolve_test_cmd(
                    base_cmd, tests, junit_xml_path=container_junit, python_executable="python3",
                )
                if use_rustc:
                    # The image does not install SLB. Supply only the trusted stdlib-only helper,
                    # isolated from repo Python modules and without mounting grader assets.
                    helper = Path(__file__).with_name("rustc_test.py").read_text(encoding="utf-8")
                    inner_cmd = ["python3", "-I", "-c", helper, *inner_cmd[3:]]
                name = generate_container_name("slb-a2")
                cmd = list(wrap_a2_test_command_in_docker(
                    ws_dir, junit_dir, inner_cmd, active_sb, container_name=name,
                    tmpfs_exec=use_rust or use_go,
                ))
                container_name = name
                run_cwd = None
                env = build_docker_client_env()
            else:
                cmd = _resolve_test_cmd(base_cmd, tests, junit_xml_path=junit_xml)
                run_cwd = str(ws_dir)
                extra_env: Dict[str, str] = {}
                if _is_pytest_command(base_cmd) or (base_cmd and base_cmd[0] in ("python", "python3")):
                    py_path = f"{ws_dir / 'src'}{os.pathsep}{ws_dir}" if (ws_dir / "src").is_dir() else str(ws_dir)
                    extra_env["PYTHONPATH"] = py_path
                if use_rustc:
                    slb_src_root = str(Path(__file__).resolve().parents[2])
                    extra_env["PYTHONPATH"] = os.pathsep.join(
                        p for p in (slb_src_root, extra_env.get("PYTHONPATH")) if p is not None
                    )
                if use_rust or use_go:
                    for k in ("HOME", "CARGO_HOME", "RUSTUP_HOME", "GOPATH", "GOCACHE", "GOMODCACHE"):
                        if k in os.environ:
                            extra_env[k] = os.environ[k]
                env = _sanitized_subprocess_env(extra_env)
        except (OSError, SandboxError) as exc:
            return "INFRA_ERROR", None, "", f"Test runner setup error: {exc}", "sandbox_error"
        if time.monotonic() >= checker_deadline:
            return "CHECKER_TIMEOUT", None, "", "Checker wall-clock budget expired before test launch", "checker_deadline"
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=run_cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            return "INFRA_ERROR", None, "", f"OS error launching test command: {exc}", "os_error"

        if selector_outcomes is not None:
            selector_outcomes.update(dict.fromkeys(tests, "UNKNOWN"))
        assert proc.stdout is not None and proc.stderr is not None
        out_reader = _BoundedTailReader(proc.stdout)
        err_reader = _BoundedTailReader(proc.stderr)
        out_reader.start()
        err_reader.start()

        # Candidate clock starts right after Popen succeeds; compare against unified checker_deadline!
        after_spawn = time.monotonic()
        if after_spawn >= checker_deadline:
            _kill_process_group_safe(proc)
            return "CHECKER_TIMEOUT", None, "", "Checker wall-clock budget expired during process startup", "checker_deadline"

        cand_deadline = after_spawn + test_deadline_seconds
        hard_deadline = min(cand_deadline, checker_deadline)
        timeout_s = hard_deadline - after_spawn
        if timeout_s <= 0:
            _kill_process_group_safe(proc)
            return "CHECKER_TIMEOUT", None, "", "Checker wall-clock budget exhausted", "checker_deadline"

        try:
            rc = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_process_group_safe(proc)
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            out_reader.join(timeout=0.5)
            err_reader.join(timeout=0.5)
            if checker_deadline <= cand_deadline:
                return "CHECKER_TIMEOUT", None, out_reader.text_tail(), err_reader.text_tail(), "checker_deadline"
            return "CANDIDATE_TIMEOUT", None, out_reader.text_tail(), err_reader.text_tail(), "candidate_deadline"

        # Always reap any background child processes in the process group even after leader exited!
        _kill_process_group_safe(proc)
        out_reader.join(timeout=1.0)
        err_reader.join(timeout=1.0)
        out_tail = out_reader.text_tail()
        err_tail = err_reader.text_tail()
        out_full = out_reader.text_tail(max_chars=_MAX_CAPTURE_BYTES)
        err_full = err_reader.text_tail(max_chars=_MAX_CAPTURE_BYTES)

        if time.monotonic() >= checker_deadline:
            return "CHECKER_TIMEOUT", rc, out_tail, err_tail, "checker_deadline"

        if docker and rc in (125, 126, 127):
            # Docker run reserves these codes for daemon/entrypoint errors (e.g. missing image/toolchain).
            return "INFRA_ERROR", rc, out_tail, err_tail or f"Docker launch failed (rc={rc})", "docker_launch_error"

        if junit_xml is not None:
            report_ws = Path("/workspace") if docker else ws_dir.resolve()
            observed: Dict[str, str] = {}
            j_status, _total_run, _fail_n, j_detail = _verify_junit_xml(
                junit_xml, tests, workspace=report_ws, node=use_node,
                require_failure_not_error=require_failure_not_error,
                selector_outcomes=observed,
            )
            if selector_outcomes is not None and (rc, j_status) in ((0, "VERIFIED_PASS"), (1, "VERIFIED_FAIL")):
                selector_outcomes.update(observed)
            if rc == 0 and j_status == "VERIFIED_PASS":
                return "PASS", rc, out_tail, err_tail, j_detail
            if rc == 1 and j_status == "VERIFIED_FAIL":
                return "FAIL", rc, out_tail, err_tail, j_detail
            return "RUNNER_INCOMPLETE", rc, out_tail, err_tail, f"rc={rc}; {j_detail}"

        def record_native(passed: bool) -> None:
            if selector_outcomes is None or not out_reader.complete:
                return
            if passed:
                selector_outcomes.update(dict.fromkeys(tests, "PASS"))
            else:
                selector_outcomes.update(_native_failure_evidence(out_full, tests, go=use_go))

        if use_rust:
            if rc == 0:
                c_status, c_detail = _verify_cargo_test_output(out_full, tests)
                if c_status == "VERIFIED_PASS":
                    record_native(True)
                    return "PASS", rc, out_tail, err_tail, c_detail
                return "RUNNER_INCOMPLETE", rc, out_tail, err_tail, c_detail
            f_status, f_detail = _verify_cargo_test_failure(out_full, tests)
            if f_status == "VERIFIED_FAIL":
                record_native(False)
                return "FAIL", rc, out_tail, err_tail, f_detail
            return "RUNNER_INCOMPLETE", rc, out_tail, err_tail, f"rc={rc}; {f_detail}"

        if use_go:
            if rc == 0:
                g_status, g_detail = _verify_go_test_output(out_full, tests)
                if g_status == "VERIFIED_PASS":
                    record_native(True)
                    return "PASS", rc, out_tail, err_tail, g_detail
                return "RUNNER_INCOMPLETE", rc, out_tail, err_tail, g_detail
            gf_status, gf_detail = _verify_go_test_failure(
                out_full, err_full, tests, require_explicit_fail=require_failure_not_error,
            )
            if gf_status == "VERIFIED_FAIL":
                record_native(False)
                return "FAIL", rc, out_tail, err_tail, gf_detail
            return "RUNNER_INCOMPLETE", rc, out_tail, err_tail, f"rc={rc}; {gf_detail}"

        return ("PASS" if rc == 0 else "FAIL"), rc, out_tail, err_tail, f"returncode={rc}"
    finally:
        if proc is not None:
            _kill_process_group_safe(proc)
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
        if container_name is not None:
            cleanup_docker_container(active_sb, container_name)
        if out_reader is not None:
            out_reader.join(timeout=0.2)
        if err_reader is not None:
            err_reader.join(timeout=0.2)
        if junit_dir is not None:
            shutil.rmtree(junit_dir, ignore_errors=True)


def _init_isolated_sandbox_git(sandbox: Path, *, checker_deadline: float) -> Dict[str, str]:
    """Initialize a strictly isolated Git repository inside `sandbox` so outer host `.git` never interferes."""
    t_rem = _remaining_timeout(checker_deadline, 10.0)
    if t_rem is None:
        raise TimeoutError("Checker wall-clock budget expired before sandbox git init")
    subprocess.run(["git", "init", "-q", str(sandbox)], check=True, env=_isolated_git_env(), timeout=t_rem)
    git_env = _isolated_git_env(git_dir=sandbox / ".git", work_tree=sandbox)
    t_rem = _remaining_timeout(checker_deadline, 10.0)
    if t_rem is None:
        raise TimeoutError("Checker wall-clock budget expired during sandbox git add")
    subprocess.run(["git", "add", "-f", "-A"], check=True, cwd=str(sandbox), env=git_env, timeout=t_rem)
    t_rem = _remaining_timeout(checker_deadline, 10.0)
    if t_rem is None:
        raise TimeoutError("Checker wall-clock budget expired during sandbox git commit")
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", "base"],
        check=True,
        cwd=str(sandbox),
        env=git_env,
        timeout=t_rem,
    )
    return git_env


def _apply_patch_isolated_and_audit(
    sandbox: Path,
    git_env: Dict[str, str],
    patch_text: str,
    *,
    stage_to_index: bool,
    checker_deadline: float,
) -> Tuple[bool, str, Tuple[str, ...]]:
    """Apply patch strictly inside isolated sandbox Git repo (never `--unsafe-paths`).

    When `stage_to_index=True`, returns Git's own authoritative touched paths and verifies zero
    symlink/submodule modes in the staged diff!
    """
    t_rem = _remaining_timeout(checker_deadline, 10.0)
    if t_rem is None:
        raise TimeoutError("Checker wall-clock budget expired before git apply")

    with tempfile.NamedTemporaryFile("wb", suffix=".patch", delete=False) as tf:
        tf.write(patch_text.encode("utf-8"))
        ppath = Path(tf.name)
    try:
        args = ["git", "apply", "--whitespace=nowarn"]
        if stage_to_index:
            args.append("--index")
        args.append(str(ppath))
        res = subprocess.run(
            args,
            cwd=str(sandbox),
            env=git_env,
            capture_output=True,
            text=True,
            timeout=t_rem,
        )
        if res.returncode != 0:
            return False, (res.stderr or res.stdout).strip(), ()
        if not stage_to_index:
            return True, "", ()

        # Authoritative Git diff inspection: exact paths & modes as actually applied by Git!
        t_rem = _remaining_timeout(checker_deadline, 10.0)
        if t_rem is None:
            raise TimeoutError("Checker wall-clock budget expired during git diff audit")
        diff_res = subprocess.run(
            ["git", "diff", "--cached", "--raw", "-z"],
            cwd=str(sandbox),
            env=git_env,
            capture_output=True,
            timeout=t_rem,
        )
        if diff_res.returncode != 0:
            return False, f"git diff --cached failed: {diff_res.stderr.decode('utf-8', 'replace')}", ()

        raw_tokens = diff_res.stdout.split(b"\x00")
        touched: Set[str] = set()
        idx = 0
        while idx < len(raw_tokens):
            hdr_b = raw_tokens[idx]
            if not hdr_b:
                idx += 1
                continue
            hdr = hdr_b.decode("utf-8", errors="strict")
            if not hdr.startswith(":"):
                return False, f"Unexpected git diff --raw record: {hdr!r}", ()
            parts = hdr[1:].split()
            if len(parts) < 5:
                return False, f"Malformed git diff --raw header: {hdr!r}", ()
            old_mode, new_mode, _old_oid, _new_oid, status = parts[:5]
            if old_mode in ("120000", "160000") or new_mode in ("120000", "160000"):
                return False, f"Git diff detected forbidden mode transition {old_mode} -> {new_mode}", ()
            status_code = status[0]
            if status_code in ("R", "C"):
                if idx + 2 >= len(raw_tokens):
                    return False, "Truncated rename/copy record in git diff --raw", ()
                p1 = raw_tokens[idx + 1].decode("utf-8", errors="strict")
                p2 = raw_tokens[idx + 2].decode("utf-8", errors="strict")
                touched.add(p1)
                touched.add(p2)
                idx += 3
            else:
                if idx + 1 >= len(raw_tokens):
                    return False, "Truncated path record in git diff --raw", ()
                p1 = raw_tokens[idx + 1].decode("utf-8", errors="strict")
                touched.add(p1)
                idx += 2

        if not touched:
            return False, "Candidate patch produced zero effective file changes in Git tree", ()
        return True, "", tuple(sorted(touched))
    finally:
        ppath.unlink(missing_ok=True)


def grade_a2_patch(
    task_dir: Union[str, Path],
    candidate_patch_path: Union[str, Path],
    *,
    budget_override: Optional[A2Budget] = None,
    sandbox: Optional[SandboxConfig] = None,
    _checker_deadline_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Grade a Track A2 unified diff patch against an isolated base_commit + frozen hidden test_patch sandbox."""
    t0 = time.monotonic()
    bundle = load_a2_task(task_dir)
    bud = budget_override or bundle.budget
    policy_overridden = bud != bundle.budget
    active_sandbox = sandbox or SandboxConfig(mode="local")
    checker_deadline = (
        _checker_deadline_override if _checker_deadline_override is not None else (t0 + bud.max_wall_seconds)
    )

    cand_p = Path(candidate_patch_path).resolve()
    evidence = _A2Evidence(bundle.f2p_tests, bundle.p2p_tests)

    def _wrap(report: VerificationReport, *, force_inofficial: bool = False) -> Dict[str, Any]:
        official_ok = (
            False
            if (force_inofficial or report.termination_reason == TerminationReason.INFRA_ERROR)
            else (active_sandbox.is_official_isolation and (not policy_overridden))
        )
        return {
            "task_id": bundle.task_id,
            "track": "A2",
            "origin_date": bundle.origin_date,
            "family": bundle.family,
            "tier": bundle.tier,
            "quadrant": bundle.quadrant,
            "isolation_mode": active_sandbox.isolation_mode,
            "policy_overridden": policy_overridden,
            "official_eligible": official_ok,
            "candidate_path": str(cand_p),
            **evidence.render(report),
        }

    if active_sandbox.mode == "docker":
        ok_docker, docker_info = (
            check_docker_available(active_sandbox) if active_sandbox.network_none
            else (False, "Track A2 Docker requires --network=none")
        )
        if not ok_docker:
            return _wrap(
                VerificationReport(
                    verdict=Verdict.INCONCLUSIVE,
                    coverage=(),
                    termination_reason=TerminationReason.INFRA_ERROR,
                    error_kind="SANDBOX_UNAVAILABLE",
                    error_message=docker_info,
                    stats=A2VerificationStats(
                        f2p_total=len(bundle.f2p_tests),
                        p2p_total=len(bundle.p2p_tests),
                        base_commit=bundle.base_commit,
                        elapsed_seconds=time.monotonic() - t0,
                    ),  # type: ignore[arg-type]
                ),
                force_inofficial=True,
            )

    if not cand_p.is_file():
        return _wrap(
            VerificationReport(
                verdict=Verdict.INVALID,
                coverage=(),
                termination_reason=TerminationReason.COMPLETED,
                error_kind="CANDIDATE_FILE_NOT_FOUND",
                error_message=f"Candidate patch not found: {cand_p}",
                stats=A2VerificationStats(
                    f2p_total=len(bundle.f2p_tests),
                    p2p_total=len(bundle.p2p_tests),
                    base_commit=bundle.base_commit,
                    elapsed_seconds=time.monotonic() - t0,
                ),  # type: ignore[arg-type]
            )
        )

    patch_text, read_err = _read_bounded_utf8_strict(cand_p, _MAX_PATCH_BYTES, "candidate patch")
    if read_err is not None or patch_text is None:
        return _wrap(
            VerificationReport(
                verdict=Verdict.INVALID,
                coverage=(),
                termination_reason=TerminationReason.COMPLETED,
                error_kind="INVALID_CANDIDATE_PATCH",
                error_message=read_err or "Unreadable candidate patch",
                stats=A2VerificationStats(
                    f2p_total=len(bundle.f2p_tests),
                    p2p_total=len(bundle.p2p_tests),
                    base_commit=bundle.base_commit,
                    elapsed_seconds=time.monotonic() - t0,
                ),  # type: ignore[arg-type]
            )
        )

    # Pre-check textual diff headers
    patch_err, text_touched = validate_unified_diff_patch(
        patch_text,
        forbidden_paths=bundle.forbidden_candidate_paths,
        allow_config_paths=bundle.allow_candidate_config_paths,
    )
    if patch_err is not None:
        return _wrap(
            VerificationReport(
                verdict=Verdict.INVALID,
                coverage=(),
                termination_reason=TerminationReason.COMPLETED,
                error_kind="INVALID_CANDIDATE_PATCH",
                error_message=patch_err,
                stats=A2VerificationStats(
                    f2p_total=len(bundle.f2p_tests),
                    p2p_total=len(bundle.p2p_tests),
                    base_commit=bundle.base_commit,
                    candidate_files_touched=text_touched,
                    elapsed_seconds=time.monotonic() - t0,
                ),  # type: ignore[arg-type]
            )
        )

    docker_ws_root: Optional[Path] = None
    if active_sandbox.mode == "docker":
        try:
            docker_ws_root = resolve_docker_staging_root(active_sandbox)
        except SandboxError as exc:
            return _wrap(
                VerificationReport(
                    verdict=Verdict.INCONCLUSIVE,
                    coverage=(),
                    termination_reason=TerminationReason.INFRA_ERROR,
                    error_kind="SANDBOX_CONFIG_ERROR",
                    error_message=str(exc),
                    stats=A2VerificationStats(
                        f2p_total=len(bundle.f2p_tests),
                        p2p_total=len(bundle.p2p_tests),
                        base_commit=bundle.base_commit,
                        elapsed_seconds=time.monotonic() - t0,
                    ),  # type: ignore[arg-type]
                ),
                force_inofficial=True,
            )

    sandbox = Path(
        tempfile.mkdtemp(
            prefix=f"slb_a2_grade_{bundle.task_id}_",
            dir=str(docker_ws_root) if docker_ws_root is not None else None,
        )
    )
    touched_files: Tuple[str, ...] = text_touched
    try:
        try:
            _extract_base_commit_to_dir(
                bundle.repo_path, bundle.base_commit, sandbox, checker_deadline=checker_deadline
            )
            git_env = _init_isolated_sandbox_git(sandbox, checker_deadline=checker_deadline)

            ok_cand, err_cand, git_touched = _apply_patch_isolated_and_audit(
                sandbox,
                git_env,
                patch_text,
                stage_to_index=True,
                checker_deadline=checker_deadline,
            )
        except (TimeoutError, subprocess.TimeoutExpired):
            return _wrap(
                VerificationReport(
                    verdict=Verdict.INCONCLUSIVE,
                    coverage=(),
                    termination_reason=TerminationReason.CHECKER_BUDGET_EXCEEDED,
                    error_kind="BUDGET_MAX_WALL_TIME",
                    error_message="Checker wall-clock budget expired during sandbox setup / patch apply",
                    stats=A2VerificationStats(
                        f2p_total=len(bundle.f2p_tests),
                        p2p_total=len(bundle.p2p_tests),
                        base_commit=bundle.base_commit,
                        candidate_files_touched=touched_files,
                        elapsed_seconds=time.monotonic() - t0,
                    ),  # type: ignore[arg-type]
                )
            )

        if not ok_cand:
            return _wrap(
                VerificationReport(
                    verdict=Verdict.INVALID,
                    coverage=(),
                    termination_reason=TerminationReason.COMPLETED,
                    error_kind="PATCH_APPLY_FAILED",
                    error_message=f"Candidate patch failed to apply cleanly to base_commit: {err_cand}",
                    stats=A2VerificationStats(
                        f2p_total=len(bundle.f2p_tests),
                        p2p_total=len(bundle.p2p_tests),
                        base_commit=bundle.base_commit,
                        candidate_files_touched=touched_files,
                        elapsed_seconds=time.monotonic() - t0,
                    ),  # type: ignore[arg-type]
                )
            )

        # Authoritative Git-verified path authorization check (eliminates any parser/git-apply skew!)
        touched_files = git_touched
        git_violations = []
        for gp in git_touched:
            perr = _validate_rel_path_safe(gp)
            if perr is not None:
                git_violations.append(perr)
                continue
            bad = _is_forbidden_path(gp, bundle.forbidden_candidate_paths, bundle.allow_candidate_config_paths)
            if bad is not None:
                git_violations.append(bad)
        if git_violations:
            return _wrap(
                VerificationReport(
                    verdict=Verdict.INVALID,
                    coverage=(),
                    termination_reason=TerminationReason.COMPLETED,
                    error_kind="INVALID_CANDIDATE_PATCH",
                    error_message=f"Git-verified patch audit rejected protected/unsafe path(s): {sorted(git_violations)}",
                    stats=A2VerificationStats(
                        f2p_total=len(bundle.f2p_tests),
                        p2p_total=len(bundle.p2p_tests),
                        base_commit=bundle.base_commit,
                        candidate_files_touched=touched_files,
                        elapsed_seconds=time.monotonic() - t0,
                    ),  # type: ignore[arg-type]
                )
            )

        # Apply frozen hidden test_patch inside the isolated sandbox repo, then remove `.git`
        try:
            ok_tp, err_tp, _ = _apply_patch_isolated_and_audit(
                sandbox,
                git_env,
                bundle.test_patch_text,
                stage_to_index=False,
                checker_deadline=checker_deadline,
            )
        except (TimeoutError, subprocess.TimeoutExpired):
            return _wrap(
                VerificationReport(
                    verdict=Verdict.INCONCLUSIVE,
                    coverage=(),
                    termination_reason=TerminationReason.CHECKER_BUDGET_EXCEEDED,
                    error_kind="BUDGET_MAX_WALL_TIME",
                    error_message="Checker wall-clock budget expired applying hidden test patch",
                    stats=A2VerificationStats(
                        f2p_total=len(bundle.f2p_tests),
                        p2p_total=len(bundle.p2p_tests),
                        base_commit=bundle.base_commit,
                        candidate_files_touched=touched_files,
                        elapsed_seconds=time.monotonic() - t0,
                    ),  # type: ignore[arg-type]
                )
            )
        shutil.rmtree(sandbox / ".git", ignore_errors=True)

        if not ok_tp:
            return _wrap(
                VerificationReport(
                    verdict=Verdict.FAIL,
                    coverage=(),
                    termination_reason=TerminationReason.COUNTEREXAMPLE_FOUND,
                    error_kind="HIDDEN_TEST_PATCH_CONFLICT",
                    error_message=f"Candidate patch conflicted with hidden test patch: {err_tp}",
                    stats=A2VerificationStats(
                        f2p_total=len(bundle.f2p_tests),
                        p2p_total=len(bundle.p2p_tests),
                        base_commit=bundle.base_commit,
                        candidate_files_touched=touched_files,
                        elapsed_seconds=time.monotonic() - t0,
                    ),  # type: ignore[arg-type]
                )
            )

        # 1. Run F2P suite
        f2p_cmd_disp = _resolve_test_cmd(bundle.test_command, bundle.f2p_tests)
        f2p_status, f2p_rc, f2p_out, f2p_err, f2p_detail = _run_test_suite_bounded(
            sandbox,
            bundle.test_command,
            bundle.f2p_tests,
            selector_outcomes=evidence.suites["f2p"],
            test_deadline_seconds=bud.test_deadline_seconds,
            checker_deadline=checker_deadline,
            sandbox_cfg=active_sandbox,
        )
        if f2p_status == "CHECKER_TIMEOUT":
            return _wrap(
                VerificationReport(
                    verdict=Verdict.INCONCLUSIVE,
                    coverage=(),
                    termination_reason=TerminationReason.CHECKER_BUDGET_EXCEEDED,
                    error_kind="BUDGET_MAX_WALL_TIME",
                    error_message="Checker wall-clock budget expired during F2P execution",
                    stats=A2VerificationStats(
                        f2p_total=len(bundle.f2p_tests),
                        p2p_total=len(bundle.p2p_tests),
                        base_commit=bundle.base_commit,
                        candidate_files_touched=touched_files,
                        elapsed_seconds=time.monotonic() - t0,
                    ),  # type: ignore[arg-type]
                )
            )
        if f2p_status == "INFRA_ERROR":
            return _wrap(
                VerificationReport(
                    verdict=Verdict.INCONCLUSIVE,
                    coverage=(),
                    termination_reason=TerminationReason.INFRA_ERROR,
                    error_kind="TEST_RUNNER_INFRA_ERROR",
                    error_message=f2p_err,
                    stats=A2VerificationStats(
                        f2p_total=len(bundle.f2p_tests),
                        p2p_total=len(bundle.p2p_tests),
                        base_commit=bundle.base_commit,
                        candidate_files_touched=touched_files,
                        elapsed_seconds=time.monotonic() - t0,
                    ),  # type: ignore[arg-type]
                )
            )
        if f2p_status == "CANDIDATE_TIMEOUT":
            return _wrap(
                VerificationReport(
                    verdict=Verdict.FAIL,
                    coverage=(),
                    termination_reason=TerminationReason.CANDIDATE_DEADLINE_VIOLATION,
                    error_kind="CANDIDATE_DEADLINE_VIOLATION",
                    error_message=f"F2P suite exceeded test_deadline_seconds={bud.test_deadline_seconds}",
                    counterexample=A2Counterexample(
                        reason="CANDIDATE_DEADLINE_VIOLATION",
                        failed_suite="f2p",
                        command=tuple(f2p_cmd_disp),
                        returncode=None,
                        stdout_tail=f2p_out,
                        stderr_tail=f2p_err,
                    ),  # type: ignore[arg-type]
                    stats=A2VerificationStats(
                        f2p_total=len(bundle.f2p_tests),
                        p2p_total=len(bundle.p2p_tests),
                        base_commit=bundle.base_commit,
                        candidate_files_touched=touched_files,
                        elapsed_seconds=time.monotonic() - t0,
                    ),  # type: ignore[arg-type]
                )
            )
        if f2p_status in ("FAIL", "RUNNER_INCOMPLETE"):
            err_k = "A2_TEST_EXECUTION_INCOMPLETE" if f2p_status == "RUNNER_INCOMPLETE" else "A2_F2P_FAILURE"
            return _wrap(
                VerificationReport(
                    verdict=Verdict.FAIL,
                    coverage=(),
                    termination_reason=TerminationReason.COUNTEREXAMPLE_FOUND,
                    error_kind=err_k,
                    error_message=f"F2P verification failed ({err_k}, returncode={f2p_rc}): {f2p_detail}",
                    counterexample=A2Counterexample(
                        reason=err_k,
                        failed_suite="f2p",
                        command=tuple(f2p_cmd_disp),
                        returncode=f2p_rc,
                        stdout_tail=f2p_out,
                        stderr_tail=f2p_err,
                    ),  # type: ignore[arg-type]
                    stats=A2VerificationStats(
                        f2p_total=len(bundle.f2p_tests),
                        f2p_passed=0,
                        p2p_total=len(bundle.p2p_tests),
                        p2p_passed=0,
                        base_commit=bundle.base_commit,
                        candidate_files_touched=touched_files,
                        elapsed_seconds=time.monotonic() - t0,
                    ),  # type: ignore[arg-type]
                )
            )

        # 2. Run P2P regression suite (if declared)
        p2p_passed = len(bundle.p2p_tests)
        if bundle.p2p_tests:
            p2p_cmd_disp = _resolve_test_cmd(bundle.test_command, bundle.p2p_tests)
            p2p_status, p2p_rc, p2p_out, p2p_err, p2p_detail = _run_test_suite_bounded(
                sandbox,
                bundle.test_command,
                bundle.p2p_tests,
                selector_outcomes=evidence.suites["p2p"],
                test_deadline_seconds=bud.test_deadline_seconds,
                checker_deadline=checker_deadline,
                sandbox_cfg=active_sandbox,
            )
            if p2p_status == "CHECKER_TIMEOUT":
                return _wrap(
                    VerificationReport(
                        verdict=Verdict.INCONCLUSIVE,
                        coverage=(f"A2_F2P({len(bundle.f2p_tests)}/{len(bundle.f2p_tests)})",),
                        termination_reason=TerminationReason.CHECKER_BUDGET_EXCEEDED,
                        error_kind="BUDGET_MAX_WALL_TIME",
                        error_message="Checker wall-clock budget expired during P2P execution",
                        stats=A2VerificationStats(
                            f2p_total=len(bundle.f2p_tests),
                            f2p_passed=len(bundle.f2p_tests),
                            p2p_total=len(bundle.p2p_tests),
                            p2p_passed=0,
                            base_commit=bundle.base_commit,
                            candidate_files_touched=touched_files,
                            elapsed_seconds=time.monotonic() - t0,
                        ),  # type: ignore[arg-type]
                    )
                )
            if p2p_status == "INFRA_ERROR":
                return _wrap(
                    VerificationReport(
                        verdict=Verdict.INCONCLUSIVE,
                        coverage=(f"A2_F2P({len(bundle.f2p_tests)}/{len(bundle.f2p_tests)})",),
                        termination_reason=TerminationReason.INFRA_ERROR,
                        error_kind="TEST_RUNNER_INFRA_ERROR",
                        error_message=p2p_err,
                        stats=A2VerificationStats(
                            f2p_total=len(bundle.f2p_tests),
                            f2p_passed=len(bundle.f2p_tests),
                            p2p_total=len(bundle.p2p_tests),
                            p2p_passed=0,
                            base_commit=bundle.base_commit,
                            candidate_files_touched=touched_files,
                            elapsed_seconds=time.monotonic() - t0,
                        ),  # type: ignore[arg-type]
                    )
                )
            if p2p_status == "CANDIDATE_TIMEOUT":
                return _wrap(
                    VerificationReport(
                        verdict=Verdict.FAIL,
                        coverage=(f"A2_F2P({len(bundle.f2p_tests)}/{len(bundle.f2p_tests)})",),
                        termination_reason=TerminationReason.CANDIDATE_DEADLINE_VIOLATION,
                        error_kind="CANDIDATE_DEADLINE_VIOLATION",
                        error_message=f"P2P regression suite exceeded test_deadline_seconds={bud.test_deadline_seconds}",
                        counterexample=A2Counterexample(
                            reason="CANDIDATE_DEADLINE_VIOLATION",
                            failed_suite="p2p",
                            command=tuple(p2p_cmd_disp),
                            returncode=None,
                            stdout_tail=p2p_out,
                            stderr_tail=p2p_err,
                        ),  # type: ignore[arg-type]
                        stats=A2VerificationStats(
                            f2p_total=len(bundle.f2p_tests),
                            f2p_passed=len(bundle.f2p_tests),
                            p2p_total=len(bundle.p2p_tests),
                            p2p_passed=0,
                            base_commit=bundle.base_commit,
                            candidate_files_touched=touched_files,
                            elapsed_seconds=time.monotonic() - t0,
                        ),  # type: ignore[arg-type]
                    )
                )
            if p2p_status in ("FAIL", "RUNNER_INCOMPLETE"):
                err_k = (
                    "A2_TEST_EXECUTION_INCOMPLETE"
                    if p2p_status == "RUNNER_INCOMPLETE"
                    else "A2_P2P_REGRESSION"
                )
                return _wrap(
                    VerificationReport(
                        verdict=Verdict.FAIL,
                        coverage=(f"A2_F2P({len(bundle.f2p_tests)}/{len(bundle.f2p_tests)})",),
                        termination_reason=TerminationReason.COUNTEREXAMPLE_FOUND,
                        error_kind=err_k,
                        error_message=f"P2P regression suite failed ({err_k}, returncode={p2p_rc}): {p2p_detail}",
                        counterexample=A2Counterexample(
                            reason=err_k,
                            failed_suite="p2p",
                            command=tuple(p2p_cmd_disp),
                            returncode=p2p_rc,
                            stdout_tail=p2p_out,
                            stderr_tail=p2p_err,
                        ),  # type: ignore[arg-type]
                        stats=A2VerificationStats(
                            f2p_total=len(bundle.f2p_tests),
                            f2p_passed=len(bundle.f2p_tests),
                            p2p_total=len(bundle.p2p_tests),
                            p2p_passed=0,
                            base_commit=bundle.base_commit,
                            candidate_files_touched=touched_files,
                            elapsed_seconds=time.monotonic() - t0,
                        ),  # type: ignore[arg-type]
                    )
                )

        if time.monotonic() >= checker_deadline:
            return _wrap(
                VerificationReport(
                    verdict=Verdict.INCONCLUSIVE,
                    coverage=(
                        f"A2_F2P({len(bundle.f2p_tests)}/{len(bundle.f2p_tests)})",
                        f"A2_P2P({p2p_passed}/{len(bundle.p2p_tests)})",
                    ),
                    termination_reason=TerminationReason.CHECKER_BUDGET_EXCEEDED,
                    error_kind="BUDGET_MAX_WALL_TIME",
                    error_message="Checker wall-clock budget expired before finalizing PASS",
                    stats=A2VerificationStats(
                        f2p_total=len(bundle.f2p_tests),
                        f2p_passed=len(bundle.f2p_tests),
                        p2p_total=len(bundle.p2p_tests),
                        p2p_passed=p2p_passed,
                        base_commit=bundle.base_commit,
                        candidate_files_touched=touched_files,
                        elapsed_seconds=time.monotonic() - t0,
                    ),  # type: ignore[arg-type]
                )
            )

        return _wrap(
            VerificationReport(
                verdict=Verdict.PASS,
                coverage=(
                    f"A2_F2P({len(bundle.f2p_tests)}/{len(bundle.f2p_tests)})",
                    f"A2_P2P({p2p_passed}/{len(bundle.p2p_tests)})",
                ),
                termination_reason=TerminationReason.COMPLETED,
                stats=A2VerificationStats(
                    f2p_total=len(bundle.f2p_tests),
                    f2p_passed=len(bundle.f2p_tests),
                    p2p_total=len(bundle.p2p_tests),
                    p2p_passed=p2p_passed,
                    base_commit=bundle.base_commit,
                    candidate_files_touched=touched_files,
                    elapsed_seconds=time.monotonic() - t0,
                ),  # type: ignore[arg-type]
            )
        )
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def verify_a2_ground_truth(
    task_dir: Union[str, Path], *, sandbox: Optional[SandboxConfig] = None,
) -> A2GroundTruthResult:
    """Automated Ground Truth self-certification gate (Proposal §5.3):
    1. Base commit + frozen hidden test_patch MUST deterministically fail F2P (verified test failure,
       NOT exit-5 zero collection, timeout, or infra error!) and pass P2P.
    2. Base commit + ground_truth_patch + frozen hidden test_patch MUST pass 100% of F2P and P2P
       under the exact same unified wall-clock deadline and path authorization policy.
    """
    t0 = time.monotonic()
    bundle = load_a2_task(task_dir)
    checker_deadline = t0 + bundle.budget.max_wall_seconds

    staging_root = None
    if sandbox is not None and sandbox.mode == "docker":
        try:
            if not sandbox.network_none:
                raise SandboxError("Track A2 Docker requires --network=none")
            available, detail = check_docker_available(sandbox)
            if not available:
                raise SandboxError(detail)
            staging_root = resolve_docker_staging_root(sandbox)
        except (OSError, SandboxError) as exc:
            return A2GroundTruthResult(
                verified=False, base_f2p_failed=False, base_p2p_passed=False,
                gt_f2p_passed=False, gt_p2p_passed=False, reason=f"BASE_F2P_INFRA_ERROR: {exc}",
                elapsed_seconds=time.monotonic() - t0,
            )
    base_sandbox = Path(tempfile.mkdtemp(prefix=f"slb_a2_gt_base_{bundle.task_id}_", dir=staging_root))
    try:
        try:
            _extract_base_commit_to_dir(
                bundle.repo_path, bundle.base_commit, base_sandbox, checker_deadline=checker_deadline
            )
            git_env = _init_isolated_sandbox_git(base_sandbox, checker_deadline=checker_deadline)
            ok_tp, err_tp, _ = _apply_patch_isolated_and_audit(
                base_sandbox,
                git_env,
                bundle.test_patch_text,
                stage_to_index=False,
                checker_deadline=checker_deadline,
            )
        except (TimeoutError, subprocess.TimeoutExpired):
            return A2GroundTruthResult(
                verified=False,
                base_f2p_failed=False,
                base_p2p_passed=False,
                gt_f2p_passed=False,
                gt_p2p_passed=False,
                reason="BASE_SETUP_TIMEOUT: checker wall-clock budget expired during base setup",
                elapsed_seconds=time.monotonic() - t0,
            )
        shutil.rmtree(base_sandbox / ".git", ignore_errors=True)

        if not ok_tp:
            return A2GroundTruthResult(
                verified=False,
                base_f2p_failed=False,
                base_p2p_passed=False,
                gt_f2p_passed=False,
                gt_p2p_passed=False,
                reason=f"Hidden test_patch failed to apply cleanly on base_commit: {err_tp}",
                elapsed_seconds=time.monotonic() - t0,
            )

        f2p_st, f2p_rc, _, _, f2p_det = _run_test_suite_bounded(
            base_sandbox,
            bundle.test_command,
            bundle.f2p_tests,
            test_deadline_seconds=bundle.budget.test_deadline_seconds,
            checker_deadline=checker_deadline, sandbox_cfg=sandbox,
        )
        base_f2p_failed = f2p_st == "FAIL"

        if not base_f2p_failed:
            if f2p_st == "PASS":
                reason = "BASE_ALREADY_PASSES_F2P: base_commit unexpectedly passed F2P tests"
            elif f2p_st == "RUNNER_INCOMPLETE":
                reason = f"BASE_F2P_RUNNER_INCOMPLETE: base F2P did not execute declared tests ({f2p_det})"
            elif f2p_st in ("CANDIDATE_TIMEOUT", "CHECKER_TIMEOUT"):
                reason = f"BASE_F2P_TIMEOUT: base F2P timed out ({f2p_st})"
            else:
                reason = f"BASE_F2P_INFRA_ERROR: base F2P runner failed (rc={f2p_rc}; {f2p_det})"
            return A2GroundTruthResult(
                verified=False,
                base_f2p_failed=False,
                base_p2p_passed=False,
                gt_f2p_passed=False,
                gt_p2p_passed=False,
                reason=reason,
                elapsed_seconds=time.monotonic() - t0,
            )

        base_p2p_passed = True
        p2p_reason: Optional[str] = None
        if bundle.p2p_tests:
            p2p_st, p2p_rc, _, _, p2p_det = _run_test_suite_bounded(
                base_sandbox,
                bundle.test_command,
                bundle.p2p_tests,
                test_deadline_seconds=bundle.budget.test_deadline_seconds,
                checker_deadline=checker_deadline, sandbox_cfg=sandbox,
            )
            base_p2p_passed = p2p_st == "PASS"
            if not base_p2p_passed:
                p2p_reason = f"BASE_FAILS_P2P: base_commit P2P status={p2p_st} (rc={p2p_rc}; {p2p_det})"
    finally:
        shutil.rmtree(base_sandbox, ignore_errors=True)

    if not base_p2p_passed:
        return A2GroundTruthResult(
            verified=False,
            base_f2p_failed=True,
            base_p2p_passed=False,
            gt_f2p_passed=False,
            gt_p2p_passed=False,
            reason=p2p_reason,
            elapsed_seconds=time.monotonic() - t0,
        )

    gt_rep = grade_a2_patch(
        task_dir,
        bundle.ground_truth_patch_path,
        sandbox=sandbox,
        _checker_deadline_override=checker_deadline,
    )
    gt_ok = gt_rep["verdict"] == Verdict.PASS.value
    gt_stats = gt_rep.get("stats", {})
    gt_f2p_passed = gt_stats.get("f2p_passed") == len(bundle.f2p_tests)
    gt_p2p_passed = gt_stats.get("p2p_passed") == len(bundle.p2p_tests)
    return A2GroundTruthResult(
        verified=gt_ok,
        base_f2p_failed=True,
        base_p2p_passed=True,
        gt_f2p_passed=gt_f2p_passed,
        gt_p2p_passed=gt_p2p_passed,
        reason=None if gt_ok else f"GROUND_TRUTH_FAILED: {gt_rep.get('error_kind')}: {gt_rep.get('error_message')}",
        elapsed_seconds=time.monotonic() - t0,
    )
