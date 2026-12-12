"""Decoupled Outer Suite Runner with Resumable Task-Level Caching for StateLogic-Bench.

Implements Proposal v1.0 §1.2 & §6.1:
- Keeps inference completely decoupled from grading: executes ANY external contestant command
  template `(model, harness, version, config)` inside a freshly exported public task directory.
- Local contestants always produce unofficial reports. Official runs isolate the contestant
  and grader in separate containers and check eligibility on every report.
- Resumable execution + policy-bound content-digest task cache (keyed on task `content_sha256`,
  contestant fingerprint, timeout, Track C language/profile, and complete sandbox settings),
  validated structurally on every cache hit.
- Strict fail-closed timeout/error enforcement (timed-out or non-zero harness runs NEVER get
  residual artifacts graded as PASS), bounded log streaming (256 KiB per stream), unconditional
  process-group SIGKILL cleanup, symlink submission rejection, and Markdown-escaped summaries.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Sequence, Tuple, cast

from slb.core import TerminationReason, Verdict, parse_json_str
from slb.sandbox import (
    ContestantSandboxConfig,
    SandboxConfig,
    build_contestant_docker_run_command,
    check_docker_available,
    cleanup_docker_container_by_bin,
    generate_container_name,
    resolve_docker_staging_root,
)
from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, _validate_report, parse_strict_iso_date, summarize_reports
from slb.snapshot import (
    BenchmarkSnapshot,
    compute_submission_sha256 as _submission_digest,
    compute_task_content_sha256,
    load_snapshot,
)
from slb.track_a.a2_grader import export_a2_task, grade_a2_patch, load_a2_task
from slb.v2.track_a_paired import (
    PairedATaskBundle,
    export_paired_a_task,
    grade_paired_a1,
    grade_paired_a2,
    load_paired_a_task,
)
from slb.v2.track_b_kernel import (
    DesignKernelTaskBundle,
    export_design_kernel_task,
    grade_design_kernel_task,
    load_design_kernel_task,
)
from slb.v2.track_c_http import HttpServiceTaskBundle, export_http_service_task, grade_http_service_task
from slb.v2.track_c_program import (
    ProgramServiceTaskBundle,
    export_program_service_task,
    grade_program_service_task,
)

_MAX_LOG_STREAM_BYTES = 256 * 1024  # 256 KiB bounded tail per stream

_V2_DESIGN_KERNEL = "v2_design_kernel"
_V2_HTTP_SQLITE = "v2_http_sqlite"
_V2_CLI_DAEMON = "v2_cli_daemon"
_V2_PAIRED_A = "v2_paired_a"
_V2_TRACKS: Mapping[str, Tuple[str, ...]] = {
    _V2_DESIGN_KERNEL: ("B",),
    _V2_HTTP_SQLITE: ("C",),
    _V2_CLI_DAEMON: ("C",),
    _V2_PAIRED_A: ("A1", "A2"),
}


def _read_task_format(meta: Mapping[str, Any]) -> Optional[str]:
    """Only a missing format marker selects legacy dispatch."""
    if "task_format" not in meta:
        return None
    task_format = meta["task_format"]
    if not isinstance(task_format, str) or task_format not in _V2_TRACKS:
        raise ValueError(f"Unsupported task_format {task_format!r}")
    return task_format


def _load_v2_task(
    task_dir: Path, task_format: str,
) -> DesignKernelTaskBundle | HttpServiceTaskBundle | ProgramServiceTaskBundle | PairedATaskBundle:
    if task_format == _V2_DESIGN_KERNEL:
        return load_design_kernel_task(task_dir)
    if task_format == _V2_HTTP_SQLITE:
        return HttpServiceTaskBundle.load(task_dir)
    if task_format == _V2_CLI_DAEMON:
        return ProgramServiceTaskBundle.load(task_dir)
    if task_format == _V2_PAIRED_A:
        return load_paired_a_task(task_dir)
    raise ValueError(f"Unsupported task_format {task_format!r}")


def _export_v2_task(
    task_dir: Path,
    out_root: Path,
    task_format: str,
    task_id: str,
    track: str,
    *,
    allow_private_anchor: bool = False,
) -> Dict[str, Any]:
    """Dispatch an already validated task to its exporter under out_root/task_id."""
    if track not in _V2_TRACKS.get(task_format, ()):
        raise ValueError(f"Task format {task_format!r} does not support track {track!r}")
    if task_format == _V2_DESIGN_KERNEL:
        return export_design_kernel_task(task_dir, out_root, allow_private_anchor=allow_private_anchor)
    dest = out_root / task_id
    if task_format == _V2_HTTP_SQLITE:
        manifest = export_http_service_task(task_dir, dest, allow_private_anchor=allow_private_anchor)
        return {**manifest, "export_dir": str(dest.resolve())}
    if task_format == _V2_CLI_DAEMON:
        manifest = export_program_service_task(task_dir, dest, allow_private_anchor=allow_private_anchor)
        return {**manifest, "export_dir": str(dest.resolve())}
    return export_paired_a_task(
        task_dir, dest, part=cast(Literal["A1", "A2"], track), allow_private_anchor=allow_private_anchor
    )


@dataclass(frozen=True)
class ContestantSpec:
    """Contestant `(model, harness, version, config)` unit + external command template."""

    command_template: Tuple[str, ...]
    model: str
    harness: str
    version: str = "0.1"
    config: Mapping[str, Any] = field(default_factory=dict)
    knowledge_cutoff: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.command_template or any(not isinstance(x, str) or not x for x in self.command_template):
            raise ValueError("command_template must be a non-empty tuple of non-empty strings")
        if not self.model or not self.model.strip():
            raise ValueError("model must be a non-empty string")
        if not self.harness or not self.harness.strip():
            raise ValueError("harness must be a non-empty string")
        if self.knowledge_cutoff is not None:
            parse_strict_iso_date(self.knowledge_cutoff, "knowledge_cutoff")

    def fingerprint(self) -> str:
        payload = {
            "command_template": list(self.command_template),
            "model": self.model,
            "harness": self.harness,
            "version": self.version,
            "config": dict(self.config),
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model": self.model,
            "harness": self.harness,
            "version": self.version,
            "config": dict(self.config),
            "knowledge_cutoff": self.knowledge_cutoff,
            "fingerprint": self.fingerprint(),
        }


@dataclass(frozen=True)
class SuiteRunConfig:
    """Execution settings for a decoupled batch benchmark run.

    Joint Track C runs evaluate one submission against all three profiles.
    """

    tasks_dir: Path
    out_dir: Path
    tracks: Tuple[str, ...] = ("B",)
    track_c_profile: str = "functional"
    track_c_lang: str = "python"
    snapshot_path: Optional[Path] = None
    include_task_ids: Optional[Tuple[str, ...]] = None
    exclude_task_ids: Tuple[str, ...] = ()
    include_private_anchors: bool = False
    contestant_timeout_seconds: Optional[float] = None
    retry_infra: bool = False
    force_rerun: bool = False
    sandbox: SandboxConfig = field(default_factory=lambda: SandboxConfig(mode="local"))
    sandbox_explicit: bool = False
    contestant_sandbox: ContestantSandboxConfig = field(default_factory=ContestantSandboxConfig)
    require_official: bool = False
    keep_exports: bool = True
    cache_from_dirs: Tuple[Path, ...] = ()
    dry_run: bool = False
    include_retired: bool = False
    track_c_joint: bool = False
    track_a_joint: bool = False

    @property
    def is_official_runner_mode(self) -> bool:
        """True iff BOTH contestant execution and grading run inside hardened official Docker sandboxes."""
        return (
            self.contestant_sandbox.is_official_contestant_isolation
            and self.sandbox.is_official_isolation
        )

    @property
    def runner_isolation_mode(self) -> str:
        if self.is_official_runner_mode:
            return "official_isolated_docker"
        if self.contestant_sandbox.mode == "docker":
            return self.contestant_sandbox.isolation_mode
        return "local_host_runner"

    def __post_init__(self) -> None:
        if not self.tracks:
            raise ValueError("tracks must be non-empty")
        for tr in self.tracks:
            if tr not in ("B", "C", "A1", "A2"):
                raise ValueError(f"Unsupported runner track {tr!r}; expected one of 'B', 'C', 'A1', 'A2'")
        if self.track_c_profile not in ("functional", "concurrent", "crash_recovery"):
            raise ValueError(f"Unsupported track_c_profile {self.track_c_profile!r}")
        if self.track_c_joint and ("C" not in self.tracks or self.track_c_profile != "functional"):
            raise ValueError("--track-c-joint requires track C and --profile functional")
        if self.track_a_joint and not {"A1", "A2"}.issubset(self.tracks):
            raise ValueError("--track-a-joint requires both A1 and A2")
        if self.track_c_lang not in ("python", "node", "go"):
            raise ValueError(f"Unsupported track_c_lang {self.track_c_lang!r}")
        cap = self.contestant_timeout_seconds
        if cap is not None and (not math.isfinite(cap) or cap <= 0):
            raise ValueError("contestant_timeout_seconds must be None or finite and > 0")


@dataclass(frozen=True)
class _ScheduledItem:
    task_id: str
    task_dir: Path
    track: str
    profile: Optional[str]
    origin_date: str
    family: str
    tier: int
    quadrant: str
    content_sha256: str
    task_format: Optional[str] = None
    language: str = "python"
    a1_mode: str = "state_machine"


def _run_profile(cfg: SuiteRunConfig, task_id: str, track: str, task_format: Optional[str]) -> Optional[str]:
    if track != "C":
        return None
    profile = cfg.track_c_profile
    if task_format == _V2_HTTP_SQLITE and cfg.track_c_lang != "python":
        raise ValueError(f"HTTP Track C task {task_id!r} requires --lang python")
    return profile


def _grading_isolation_mode(item: _ScheduledItem, sandbox: SandboxConfig) -> str:
    if item.task_format in (_V2_DESIGN_KERNEL, _V2_HTTP_SQLITE, _V2_CLI_DAEMON):
        return sandbox.isolation_mode
    if item.track == "A1" and item.a1_mode == "exec_repro":
        return sandbox.isolation_mode
    if item.track in ("B", "A1"):
        return "in_process_formal"
    return sandbox.isolation_mode


def _paths_overlap(a: Path, b: Path) -> bool:
    ra = a.resolve()
    rb = b.resolve()
    if ra == rb:
        return True
    try:
        ra.relative_to(rb)
        return True
    except ValueError:
        pass
    try:
        rb.relative_to(ra)
        return True
    except ValueError:
        return False


def _ensure_safe_subpath(root: Path, child: Path) -> Path:
    if _has_symlink_component(child):
        raise ValueError(f"Refusing symlinked runner path: {child}")
    resolved_root = root.resolve()
    resolved_child = child.resolve()
    try:
        resolved_child.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"Runner path {resolved_child} escapes output root {resolved_root}") from exc
    return resolved_child


def _has_symlink_component(path: Path) -> bool:
    # Check top-down on the lexical path, before resolve() could hide a
    # symlinked directory (including one swapped in by the contestant).
    return any(component.is_symlink() for component in reversed((path, *path.parents)))


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n")


def _track_folder_key(track: str, profile: Optional[str]) -> str:
    if track == "C":
        return f"C_{profile or 'sequential'}"
    return track


def _submission_filename(
    track: str,
    track_c_lang: str,
    task_format: Optional[str] = None,
    language: str = "python",
) -> str:
    if task_format == _V2_DESIGN_KERNEL:
        return {
            "python": "solution.py",
            "typescript": "solution.ts",
            "go": "solution.go",
            "rust": "solution.rs",
        }.get(language, "solution.py")
    if task_format == _V2_HTTP_SQLITE:
        return "server.py"
    if task_format == _V2_CLI_DAEMON:
        return "workspace"
    if track == "A1":
        return "a1_submission.json"
    if track == "B":
        return "candidate.json"
    if track == "A2":
        return "candidate.patch"
    if track_c_lang == "python":
        return "candidate.py"
    if track_c_lang == "node":
        return "candidate.mjs"
    return "candidate_bin"


def _compute_cache_policy_digest(
    contestant: ContestantSpec,
    cfg: SuiteRunConfig,
    item: _ScheduledItem,
) -> str:
    """Hash ALL score-affecting runner/sandbox parameters so stale caches never survive policy changes."""
    payload = {
        "schema": "slb.runner_cache/0.2",
        "contestant_fingerprint": contestant.fingerprint(),
        "track": item.track,
        "profile": item.profile,
        "track_c_lang": cfg.track_c_lang if item.track == "C" else None,
        "contestant_timeout_seconds": (
            None if cfg.contestant_timeout_seconds is None else float(cfg.contestant_timeout_seconds)
        ),
        "sandbox": "in_process_formal" if item.track == "B" else cfg.sandbox.to_dict(),
    }
    # Preserve byte-for-byte legacy cache policy keys; bind v2 cache entries to
    # the actual grading backend as well as the task format.
    if item.task_format is not None:
        # Old paired A1 PASS reports may include contradictory transition statuses.
        payload["schema"] = "slb.runner_cache/0.3"
        payload["task_format"] = item.task_format
        if item.track == "A1" and item.a1_mode != "exec_repro":
            payload["sandbox"] = "in_process_formal"
        else:
            policy = cfg.sandbox.to_dict()
            if cfg.sandbox.mode == "docker":
                policy.update(docker_bin=cfg.sandbox.docker_bin, staging_dir=cfg.sandbox.staging_dir)
            payload["sandbox"] = policy
            if item.track == "A1":
                payload["a1_mode"] = item.a1_mode
        if item.task_format == _V2_HTTP_SQLITE and any("{prompt_file}" in tok for tok in contestant.command_template):
            payload["prompt_file"] = _prompt_filename(item)
        if item.task_format in (_V2_DESIGN_KERNEL, _V2_CLI_DAEMON):
            from slb._plugin_loader import compute_private_plugins_digest

            priv_subdir = "design_kernels" if item.task_format == _V2_DESIGN_KERNEL else "program_services"
            priv_digest = compute_private_plugins_digest(priv_subdir)
            if priv_digest is not None:
                payload["private_plugins_sha256"] = priv_digest
    if cfg.contestant_sandbox.mode != "local":
        payload["runner_isolation_mode"] = cfg.runner_isolation_mode
        csb = cfg.contestant_sandbox.to_dict()
        csb.update(docker_bin=cfg.contestant_sandbox.docker_bin, staging_dir=cfg.contestant_sandbox.staging_dir)
        payload["contestant_sandbox"] = csb
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _discover_scheduled_items(cfg: SuiteRunConfig) -> Tuple[List[_ScheduledItem], Optional[BenchmarkSnapshot], bool]:
    """Resolve the deterministic list of `(track, task_id)` items to run."""
    tasks_root = cfg.tasks_dir.resolve()
    if not tasks_root.is_dir():
        raise FileNotFoundError(f"Tasks directory not found: {tasks_root}")

    include_set = set(cfg.include_task_ids) if cfg.include_task_ids is not None else None
    exclude_set = set(cfg.exclude_task_ids)
    tracks_set = set(cfg.tracks)

    snapshot: Optional[BenchmarkSnapshot] = None
    items: List[_ScheduledItem] = []

    if cfg.snapshot_path is not None:
        snapshot = load_snapshot(cfg.snapshot_path)
        # Rolling snapshots span releases; the manifest, not a directory scan,
        # still determines the roster, order and expected content of each task.
        roots = [tasks_root, *sorted(tasks_root.glob("tasks_v[0-9]*_[0-9]*"))]
        for entry in snapshot.entries:
            if entry.retired and not cfg.include_retired:
                continue
            if entry.is_private_anchor and not cfg.include_private_anchors:
                continue
            if entry.track not in tracks_set:
                continue
            if include_set is not None and entry.task_id not in include_set:
                continue
            if entry.task_id in exclude_set:
                continue
            matches = [root / entry.task_id for root in roots if (root / entry.task_id).is_dir()]
            if not matches:
                raise FileNotFoundError(f"Snapshot task {entry.task_id!r} missing under {tasks_root}")
            if len(matches) > 1:
                raise ValueError(f"Ambiguous snapshot task {entry.task_id!r} under {tasks_root}")
            tdir = matches[0].resolve()
            try:
                tdir.relative_to(tasks_root)
            except ValueError as exc:
                raise ValueError(f"Snapshot task {entry.task_id!r} escapes tasks_dir") from exc
            # Cross-check loaded task metadata agrees with manifest ID & track.
            meta = parse_json_str((tdir / "task.json").read_text(encoding="utf-8"))
            task_format = _read_task_format(meta)
            if task_format is not None:
                bundle = _load_v2_task(tdir, task_format)
                if bundle.task_id != entry.task_id or entry.track not in _V2_TRACKS[task_format]:
                    raise ValueError(
                        f"Task metadata mismatch for {tdir}: id={bundle.task_id!r}, tracks={_V2_TRACKS[task_format]}"
                    )
            elif entry.track == "A2":
                loaded_a2 = load_a2_task(tdir)
                if loaded_a2.task_id != entry.task_id:
                    raise ValueError(f"Task ID mismatch for {tdir}: {loaded_a2.task_id!r} != {entry.task_id!r}")
            else:
                raise ValueError(
                    f"Unsupported legacy EFSM task {tdir} (archived in git tag v2027.02.0-legacy)"
                )
            live_sha = compute_task_content_sha256(tdir)
            if live_sha != entry.content_sha256:
                raise ValueError(
                    f"Task {entry.task_id!r} content_sha256 mismatch vs snapshot {snapshot.snapshot_version}: "
                    f"live={live_sha} != snapshot={entry.content_sha256}"
                )
            a1_mode = "state_machine"
            if task_format == _V2_PAIRED_A and isinstance(meta.get("a1"), dict):
                a1_mode = str(meta["a1"].get("mode", "state_machine"))
            items.append(
                _ScheduledItem(
                    task_id=entry.task_id,
                    task_dir=tdir,
                    track=entry.track,
                    profile=_run_profile(cfg, entry.task_id, entry.track, task_format),
                    origin_date=entry.origin_date,
                    family=entry.family,
                    tier=entry.tier,
                    quadrant=entry.quadrant,
                    content_sha256=live_sha,
                    task_format=task_format,
                    language=str(meta.get("language", "python")),
                    a1_mode=a1_mode,
                )
            )
        is_full_snapshot_slice = (
            include_set is None
            and not exclude_set
            and (not cfg.include_private_anchors)
        )
        return items, snapshot, is_full_snapshot_slice

    # Directory discovery mode (no snapshot manifest)
    for tdir in sorted(p for p in tasks_root.iterdir() if p.is_dir() and (p / "task.json").is_file()):
        meta = parse_json_str((tdir / "task.json").read_text(encoding="utf-8"))
        id_field = "task_id" if "task_format" in meta else "id"
        tid = str(meta.get(id_field, tdir.name))
        if include_set is not None and tid not in include_set:
            continue
        if tid in exclude_set:
            continue
        task_format = _read_task_format(meta)
        if task_format is not None:
            selected = [track for track in _V2_TRACKS[task_format] if track in tracks_set]
            if not selected:
                continue
            bundle = _load_v2_task(tdir, task_format)
            if getattr(bundle, "private_anchor", False) and not cfg.include_private_anchors:
                continue
            digest = compute_task_content_sha256(tdir)
            a1_mode = str(bundle.a1.mode) if isinstance(bundle, PairedATaskBundle) else "state_machine"
            for track in selected:
                items.append(
                    _ScheduledItem(
                        task_id=bundle.task_id,
                        task_dir=tdir,
                        track=track,
                        profile=_run_profile(cfg, bundle.task_id, track, task_format),
                        origin_date=bundle.origin_date,
                        family=bundle.family,
                        tier=bundle.tier,
                        quadrant=bundle.quadrant,
                        content_sha256=digest,
                        task_format=task_format,
                        language=str(getattr(bundle, "language", "python")),
                        a1_mode=a1_mode,
                    )
                )
            continue
        digest = compute_task_content_sha256(tdir)
        if meta.get("track") == "A2":
            if "A2" not in tracks_set:
                continue
            b_a2 = load_a2_task(tdir)
            items.append(
                _ScheduledItem(
                    task_id=b_a2.task_id,
                    task_dir=tdir,
                    track="A2",
                    profile=None,
                    origin_date=b_a2.origin_date,
                    family=b_a2.family,
                    tier=b_a2.tier,
                    quadrant=b_a2.quadrant,
                    content_sha256=digest,
                )
            )
        else:
            if not (tracks_set & {"B", "C"}):
                continue
            raise ValueError(
                f"Unsupported legacy EFSM task {tdir} (archived in git tag v2027.02.0-legacy)"
            )
    items.sort(key=lambda x: (x.track, x.task_id))
    for prev, curr in zip(items, items[1:]):
        if (prev.track, prev.task_id) == (curr.track, curr.task_id):
            raise ValueError(f"Duplicate scheduled task {curr.track}:{curr.task_id}")
    return items, None, False


def _kill_pg_safe(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


class _BoundedStreamTail(threading.Thread):
    """Consume a pipe up to a bounded tail byte cap so verbose harnesses cannot exhaust RAM."""

    def __init__(self, stream: Any, max_bytes: int = _MAX_LOG_STREAM_BYTES) -> None:
        super().__init__(daemon=True)
        self.stream = stream
        self.max_bytes = max_bytes
        self._buf = bytearray()
        self.truncated = False

    def run(self) -> None:
        try:
            while True:
                chunk = self.stream.read(8192)
                if not chunk:
                    break
                self._buf.extend(chunk)
                if len(self._buf) > self.max_bytes:
                    self.truncated = True
                    del self._buf[: len(self._buf) - self.max_bytes]
        except Exception:
            pass
        finally:
            try:
                self.stream.close()
            except Exception:
                pass

    def text(self) -> str:
        prefix = "[...truncated...]\n" if self.truncated else ""
        return prefix + bytes(self._buf).decode("utf-8", errors="replace")


def _render_command_template(
    template: Sequence[str],
    mapping: Mapping[str, str],
) -> List[str]:
    rendered: List[str] = []
    for arg in template:
        out = arg
        for k, v in mapping.items():
            out = out.replace("{" + k + "}", v)
        rendered.append(out)
    return rendered


def _inspect_cached_report(
    report_path: Path,
    item: _ScheduledItem,
    policy_digest: str,
    cfg: SuiteRunConfig,
) -> Tuple[Optional[Dict[str, Any]], str]:
    if cfg.force_rerun:
        return None, "FORCE_RERUN"
    if report_path.is_symlink() or not report_path.is_file():
        return None, "NEW"
    try:
        rep = json.loads(report_path.read_text(encoding="utf-8"))
        if not isinstance(rep, dict):
            return None, "INVALID_CACHE"
        _validate_report(rep, 0)
    except Exception:
        return None, "INVALID_CACHE"
    if (
        rep.get("task_id") != item.task_id
        or rep.get("track") != item.track
        or rep.get("task_format") != item.task_format
        or rep.get("family") != item.family
        or rep.get("origin_date") != item.origin_date
        or type(rep.get("tier")) is not int
        or rep["tier"] != item.tier
        or rep.get("quadrant") != item.quadrant
    ):
        return None, "METADATA_MISMATCH"
    if item.track == "C" and not _report_matches_profile(rep, item):
        return None, "PROFILE_MISMATCH"
    if item.track == "A1" and (rep.get("a1_mode") or "state_machine") != item.a1_mode:
        return None, "MODE_MISMATCH"
    if rep.get("content_sha256") != item.content_sha256:
        return None, "CONTENT_MISMATCH"
    if cfg.is_official_runner_mode:
        if rep.get("termination_reason") != TerminationReason.INFRA_ERROR.value and rep.get("official_eligible") is not True:
            return None, "POLICY_MISMATCH"
    else:
        if rep.get("official_eligible") is not False:
            return None, "POLICY_MISMATCH"
    rmeta = rep.get("runner_meta")
    if not isinstance(rmeta, dict):
        return None, "POLICY_MISMATCH"
    if rmeta.get("cache_policy_digest") != policy_digest:
        return None, "POLICY_MISMATCH"
    if cfg.retry_infra and rep.get("termination_reason") == TerminationReason.INFRA_ERROR.value:
        return None, "RETRY_INFRA"
    return rep, "CACHE_HIT"


def _resolve_cache_from_dirs(cache_from_dirs: Sequence[Path], out_root: Path) -> List[Path]:
    resolved: List[Path] = []
    seen = {out_root}
    for raw in cache_from_dirs:
        p = Path(raw)
        if p.is_symlink():
            raise ValueError(f"Refusing symlinked cache_from directory: {p}")
        rp = p.resolve()
        if not rp.is_dir():
            raise FileNotFoundError(f"cache_from directory does not exist: {p}")
        if rp in seen:
            continue
        seen.add(rp)
        resolved.append(rp)
    return resolved


def _lookup_cached_report(
    out_root: Path,
    cache_from_roots: Sequence[Path],
    tkey: str,
    item: _ScheduledItem,
    policy_digest: str,
    cfg: SuiteRunConfig,
) -> Tuple[Optional[Dict[str, Any]], Optional[Path], str]:
    """Check out_root first, then read-only cache_from_roots.

    Returns `(report_or_None, source_path_or_None, status_reason)`.
    """
    local_path = _ensure_safe_subpath(out_root, out_root / "reports" / tkey / f"{item.task_id}.report.json")
    rep, local_reason = _inspect_cached_report(local_path, item, policy_digest, cfg)
    if rep is not None:
        return rep, local_path, "CACHED"
    if cfg.force_rerun:
        return None, None, "FORCE_RERUN"

    miss_reason = local_reason
    for ext_root in cache_from_roots:
        candidates = (
            ext_root / "reports" / tkey / f"{item.task_id}.report.json",
            ext_root / tkey / f"{item.task_id}.report.json",
        )
        for cand in candidates:
            if not cand.exists() and not cand.is_symlink():
                continue
            ext_rep, ext_reason = _inspect_cached_report(cand, item, policy_digest, cfg)
            if ext_rep is not None:
                return ext_rep, cand, "CACHED_EXTERNAL"
            if miss_reason == "NEW" and ext_reason != "NEW":
                miss_reason = ext_reason
    return None, None, miss_reason


def _copy_external_submission_if_present(
    source_report: Path,
    out_root: Path,
    tkey: str,
    task_id: str,
) -> None:
    """Best-effort read-only copy of cached submission artifacts alongside an externally reused report."""
    # source_report is either <cache_root>/reports/<tkey>/<task_id>.report.json
    # or <cache_root>/<tkey>/<task_id>.report.json
    if source_report.parent.name != tkey or source_report.parent.parent.name != "reports":
        return
    src_sub_dir = source_report.parent.parent.parent / "submissions" / tkey / task_id
    if not src_sub_dir.is_dir() or _has_symlink_component(src_sub_dir) or _contains_any_symlink(src_sub_dir):
        return
    dst_sub_dir = _ensure_safe_subpath(out_root, out_root / "submissions" / tkey / task_id)
    if dst_sub_dir.exists():
        return
    dst_sub_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_sub_dir, dst_sub_dir, symlinks=False)


def _report_matches_profile(rep: Mapping[str, Any], item: _ScheduledItem) -> bool:
    if item.task_format == _V2_HTTP_SQLITE:
        return rep.get("http_profile") == item.profile and rep.get("profile") == _scoring_profile(item)
    if item.task_format == _V2_CLI_DAEMON:
        return rep.get("program_profile") == item.profile and rep.get("profile") == _scoring_profile(item)
    return rep.get("profile") == item.profile


def _scoring_profile(item: _ScheduledItem) -> Optional[str]:
    # The v2 Track C engines preserve transport-specific profiles separately from
    # the profile accepted by the legacy scorer.
    return "sequential" if item.task_format in (_V2_HTTP_SQLITE, _V2_CLI_DAEMON) and item.profile == "functional" else item.profile


def _prompt_filename(item: _ScheduledItem) -> str:
    if item.task_format == _V2_HTTP_SQLITE:
        return "intent.md" if (item.task_dir / "intent.md").is_file() else "design_spec.md"
    if item.task_format == _V2_CLI_DAEMON:
        return "intent.md"
    if item.task_format == _V2_PAIRED_A:
        return f"{item.track.lower()}_prompt.md"
    return "prompt.md"


def _grade_v2_item(
    item: _ScheduledItem, output_path: Path, sandbox: SandboxConfig, *, seed: Optional[int] = None,
) -> Dict[str, Any]:
    if item.task_format == _V2_DESIGN_KERNEL:
        kwargs = {} if seed is None else {"seed": seed}
        rep = grade_design_kernel_task(item.task_dir, output_path, sandbox=sandbox, **kwargs)
    elif item.task_format == _V2_HTTP_SQLITE:
        rep = grade_http_service_task(item.task_dir, output_path, profile=item.profile or "functional", sandbox=sandbox)
        if rep.get("content_sha256") != item.content_sha256:
            raise ValueError(
                f"Task {item.task_id!r} grader content_sha256 mismatch: "
                f"grader={rep.get('content_sha256')!r} != pre={item.content_sha256}"
            )
        if not _report_matches_profile(rep, item):
            raise ValueError(f"Task {item.task_id!r} grader returned mismatched HTTP profile")
    elif item.task_format == _V2_CLI_DAEMON:
        rep = grade_program_service_task(item.task_dir, output_path, profile=item.profile or "functional", sandbox=sandbox)
        if rep.get("content_sha256") != item.content_sha256:
            raise ValueError(
                f"Task {item.task_id!r} grader content_sha256 mismatch: "
                f"grader={rep.get('content_sha256')!r} != pre={item.content_sha256}"
            )
        if not _report_matches_profile(rep, item):
            raise ValueError(f"Task {item.task_id!r} grader returned mismatched program profile")
    elif item.task_format == _V2_PAIRED_A and item.track == "A1":
        rep = grade_paired_a1(item.task_dir, output_path, sandbox=sandbox)
    elif item.task_format == _V2_PAIRED_A and item.track == "A2":
        rep = grade_paired_a2(item.task_dir, output_path, sandbox=sandbox)
    else:
        raise ValueError(f"Unsupported runner task format/track: {item.task_format!r}/{item.track!r}")
    if rep.get("task_id") != item.task_id or rep.get("track") != item.track:
        raise ValueError(f"Grader report metadata mismatch for {item.track}:{item.task_id}")
    if item.track == "A1" and (rep.get("a1_mode") or "state_machine") != item.a1_mode:
        raise ValueError(
            f"Grader report a1_mode mismatch for A1:{item.task_id}: "
            f"got {rep.get('a1_mode')!r}, expected {item.a1_mode!r}"
        )
    return rep


def _verify_item_content(item: _ScheduledItem) -> str:
    digest = compute_task_content_sha256(item.task_dir)
    if digest != item.content_sha256:
        raise ValueError(f"Task {item.task_id!r} mutated during run (pre={item.content_sha256} != post={digest})")
    return digest


def _synthesize_runner_failure_report(
    item: _ScheduledItem,
    *,
    verdict: Verdict,
    termination_reason: TerminationReason,
    error_kind: str,
    error_message: str,
    candidate_path: Path,
    sandbox: SandboxConfig,
    official_eligible: bool = False,
) -> Dict[str, Any]:
    iso = _grading_isolation_mode(item, sandbox)
    rep: Dict[str, Any] = {
        "task_id": item.task_id,
        "track": item.track,
        "origin_date": item.origin_date,
        "family": item.family,
        "tier": item.tier,
        "quadrant": item.quadrant,
        "content_sha256": item.content_sha256,
        "isolation_mode": iso,
        "policy_overridden": False,
        "official_eligible": bool(official_eligible and termination_reason != TerminationReason.INFRA_ERROR),
        "candidate_path": str(candidate_path),
        "verdict": verdict.value,
        "score": 0,
        "coverage": [],
        "termination_reason": termination_reason.value,
        "error_kind": error_kind,
        "error_message": error_message,
        "counterexample": None,
        "lint": None,
        "stats": {},
    }
    if item.task_format == _V2_DESIGN_KERNEL:
        rep["verification_mode"] = "v2_design_kernel"
    if item.track == "A1" and item.a1_mode == "exec_repro":
        rep["a1_mode"] = "exec_repro"
    if item.track == "C":
        rep["profile"] = _scoring_profile(item)
        if item.task_format == _V2_HTTP_SQLITE:
            rep["http_profile"] = item.profile
        elif item.task_format == _V2_CLI_DAEMON:
            rep["program_profile"] = item.profile
    return rep


def _contains_any_symlink(root: Path) -> bool:
    if root.is_symlink():
        return True
    if not root.exists():
        return False
    if root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dp = Path(dirpath)
            if dp.is_symlink():
                return True
            for name in (*dirnames, *filenames):
                if (dp / name).is_symlink():
                    return True
    return False


def _generation_meta(meta: Mapping[str, Any]) -> Dict[str, Any]:
    """Only contestant evidence survives regrading, never prior grader or review metadata."""
    fields = ("contestant_model", "contestant_harness", "contestant_version", "contestant_outcome",
              "contestant_fingerprint", "contestant_wall_seconds", "runner_isolation_mode", "token_usage",
              "contestant_exit_code", "contestant_timeout_seconds", "contestant_sandbox_isolation_mode")
    return {key: meta[key] for key in fields if key in meta}


def _verifier_revision(item: _ScheduledItem) -> Optional[int]:
    if item.task_format == _V2_DESIGN_KERNEL:
        return load_design_kernel_task(item.task_dir).verifier_revision()
    if item.task_format == _V2_CLI_DAEMON:
        return ProgramServiceTaskBundle.load(item.task_dir).verifier_revision(item.profile or "functional")
    return None


def _stale_grade(item: _ScheduledItem, report: Mapping[str, Any]) -> bool:
    if report["verdict"] not in ("PASS", "FAIL"):
        return False
    # A contestant timeout is a runner result, not a grade of the leftover output.
    if (report["runner_meta"].get("contestant_outcome") == "TIMEOUT"
            and report.get("error_kind") == "CONTESTANT_WALL_TIMEOUT"):
        return False
    current = _verifier_revision(item)
    if current is None:
        return False
    # Pre-revision reports were produced by the original verifier.
    saved = report.get("verifier_revision", 1)
    if type(saved) is not int or saved < 1:
        raise ValueError(f"Invalid verifier revision for {item.task_id}")
    if saved == current:
        return False
    if report["runner_meta"].get("contestant_outcome") != "OK":
        raise ValueError(f"Cannot regrade without successful submission: {item.task_id}")
    return True


def _validate_adjudication(path: Path, report: Mapping[str, Any], replacement: Mapping[str, Any]) -> None:
    """Require the same provenance for release imports and legacy B cache replay."""
    original = report["runner_meta"]
    revised = replacement.get("runner_meta")
    if not isinstance(revised, dict):
        raise ValueError(f"Missing adjudication metadata for {path.name}")
    if (revised.get("original_sha256") != hashlib.sha256(path.read_bytes()).hexdigest()
            or revised.get("regraded_from") != str(path.relative_to(path.parents[2]))
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(revised.get("grader_image_id")))
            or any(revised.get(k) != original.get(k) for k in (
                "contestant_fingerprint", "contestant_model", "contestant_harness", "contestant_version",
                "contestant_outcome", "contestant_wall_seconds", "token_usage", "runner_isolation_mode"))
            or any(report.get(k) != replacement.get(k) for k in (
                "task_id", "track", "content_sha256", "task_format", "program_profile", "profile",
                "official_eligible", "isolation_mode", "policy_overridden"))):
        raise ValueError(f"Conflicting adjudication for {path.name}")
    if report["track"] == "B":
        stats = replacement.get("stats")
        raw_stats = report.get("stats")
        if (not isinstance(stats, dict) or type(stats.get("seed")) is not int
                or not isinstance(raw_stats, dict) or type(raw_stats.get("seed")) is not int
                or stats["seed"] != raw_stats["seed"]):
            raise ValueError("B adjudication changed the seed")


def _legacy_b_digest(source: Path, report: Mapping[str, Any]) -> str:
    # The original runner did not hash B answers. Only a prior, bound adjudication
    # can supply this evidence; never manufacture it by hashing today's file.
    path = source.parents[2] / "adjudication" / "B" / source.name
    if _has_symlink_component(path) or not path.is_file():
        raise ValueError(f"Missing Track B submission evidence for {source.name}")
    reviewed = json.loads(path.read_bytes())
    if not isinstance(reviewed, dict):
        raise ValueError(f"Invalid Track B adjudication for {source.name}")
    _validate_adjudication(source, report, reviewed)
    return reviewed.get("submission_sha256", "")


def _check_submission(item: _ScheduledItem, artifact: Path, digest: str) -> None:
    if item.task_format == _V2_DESIGN_KERNEL:
        if _has_symlink_component(artifact) or not artifact.is_file():
            raise ValueError(f"Missing or symlinked Track B submission: {artifact}")
        with artifact.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
    else:
        actual = _submission_digest(artifact)
    if actual != digest:
        raise ValueError(f"Track {item.track} submission changed or unbound: {item.task_id}")


def _regrade_saved(
    item: _ScheduledItem, artifact: Path, digest: str, sandbox: SandboxConfig, eligible: bool,
    *, seed: Optional[int] = None,
) -> Dict[str, Any]:
    _check_submission(item, artifact, digest)
    rep = _grade_v2_item(item, artifact, sandbox, seed=seed)
    _check_submission(item, artifact, digest)
    if item.task_format == _V2_DESIGN_KERNEL and rep.get("submission_sha256") != digest:
        raise ValueError(f"Staged Track B submission mismatch: {item.task_id}")
    rep["content_sha256"] = _verify_item_content(item)
    rep["submission_sha256"] = digest
    rep["official_eligible"] = bool(eligible and rep.get("official_eligible"))
    return rep


@dataclass(frozen=True)
class _JointProfile:
    item: _ScheduledItem
    policy: str
    report: Optional[Dict[str, Any]]
    source: Optional[Path]
    stale: bool


def _plan_c_profiles(
    primary: Mapping[str, Any], item: _ScheduledItem, cfg: SuiteRunConfig, out_root: Path,
    cache_roots: Optional[Sequence[Path]],
) -> List[_JointProfile]:
    meta = primary["runner_meta"]
    digest = primary.get("submission_sha256")
    plan = []
    for profile in DEFAULT_TRACK_C_JOINT_PROFILES[1:]:
        other = replace(item, profile=profile)
        # Never mix in a standalone grade for an independently generated answer.
        policy = hashlib.sha256(
            f"joint-c:{meta['cache_policy_digest']}:{digest}:{profile}".encode()
        ).hexdigest()
        cached = source = None
        if digest and cache_roots is not None:
            cached, source, _ = _lookup_cached_report(
                out_root, cache_roots, _track_folder_key("C", profile), other, policy, cfg,
            )
            if cached and cached.get("submission_sha256") != digest:
                cached = source = None
        plan.append(_JointProfile(other, policy, cached, source, bool(cached and _stale_grade(other, cached))))
    return plan


@dataclass(frozen=True)
class _ReplayPlan:
    artifact: Path
    digest: Optional[str]
    stale: bool
    seed: Optional[int]
    joint: List[_JointProfile]

    @property
    def regrade_profiles(self) -> List[str]:
        profiles = ["functional"] if self.joint and self.stale else []
        return profiles + [s.item.profile for s in self.joint if s.item.profile and (s.stale or not s.report)]


def _plan_replay(
    item: _ScheduledItem, report: Mapping[str, Any], source: Path, cfg: SuiteRunConfig,
    out_root: Path, cache_roots: Sequence[Path],
) -> _ReplayPlan:
    """Preflight the same archived bytes and profile decisions for dry-run and execution."""
    stale = _stale_grade(item, report)
    joint = cfg.track_c_joint and item.track == "C"
    seed = None
    if stale and item.task_format == _V2_DESIGN_KERNEL:
        stats = report.get("stats")
        seed = stats.get("seed") if isinstance(stats, dict) else None
        if type(seed) is not int:
            raise ValueError(f"Cannot regrade without original Track B seed: {item.task_id}")
    key = _track_folder_key(item.track, item.profile)
    relative = Path("submissions") / key / item.task_id / _submission_filename(
        item.track, cfg.track_c_lang, item.task_format, item.language,
    )
    artifact = out_root / relative
    digest = report.get("submission_sha256")
    if stale or (joint and digest is not None):
        if source.parent.parent.name != "reports":
            raise ValueError(f"Cannot locate archived submission for {source}")
        if (item.task_format == _V2_DESIGN_KERNEL and "submission_sha256" not in report
                and "verifier_revision" not in report):
            digest = _legacy_b_digest(source, report)
        archived = source.parents[2] / relative
        _check_submission(item, archived, digest)
        if archived != artifact:
            if artifact.parent.exists():
                _check_submission(item, artifact, digest)
            elif _contains_any_symlink(archived.parent):
                raise ValueError(f"Cannot copy symlinked submission: {archived.parent}")
    elif joint and report["runner_meta"]["contestant_outcome"] == "OK" and report["verdict"] != "INVALID":
        raise ValueError(f"Cannot join an unbound Track C submission: {item.task_id}")
    profiles = _plan_c_profiles(report, item, cfg, out_root, cache_roots) if joint else []
    return _ReplayPlan(artifact, digest, stale, seed, profiles)


def _remaining_c_profiles(
    primary: Dict[str, Any], artifact: Path, cfg: SuiteRunConfig, out_root: Path, plan: Sequence[_JointProfile],
) -> List[Dict[str, Any]]:
    """Grade the saved generation without invoking a contestant or multiplying its usage."""
    meta = primary["runner_meta"]
    digest = primary.get("submission_sha256")
    results = []
    for step in plan:
        other = step.item
        dest = _ensure_safe_subpath(
            out_root, out_root / "reports" / _track_folder_key("C", other.profile) / f"{other.task_id}.report.json",
        )
        if step.report and not step.stale:
            if step.source != dest:
                _atomic_write_json(dest, step.report)
            results.append(step.report)
            continue
        if digest is None:
            # No valid submission was produced. Never execute leftover output from failed runs.
            rep = _synthesize_runner_failure_report(
                other, verdict=Verdict(primary["verdict"]),
                termination_reason=TerminationReason(primary["termination_reason"]),
                error_kind=primary.get("error_kind") or "INVALID_SUBMISSION",
                error_message="No usable submission from the shared contestant invocation.",
                candidate_path=artifact, sandbox=cfg.sandbox, official_eligible=primary["official_eligible"],
            )
            rep["task_format"] = other.task_format
        else:
            rep = _regrade_saved(other, artifact, digest, cfg.sandbox, primary["official_eligible"])
        rep["runner_meta"] = {
            **{key: meta[key] for key in (
                "contestant_fingerprint", "contestant_model", "contestant_harness", "contestant_version",
                "contestant_outcome", "runner_isolation_mode", "sandbox_isolation_mode",
            )},
            "cache_policy_digest": step.policy,
            "regraded_from": f"reports/C_functional/{other.task_id}.report.json",
            "cached": False,
        }
        if step.stale and step.report:
            rep["runner_meta"]["regraded_from_revision"] = step.report.get("verifier_revision", 1)
        _atomic_write_json(dest, rep)
        results.append(rep)
    return results


def _chmod_world_writable_tree(root: Path) -> None:
    os.chmod(root, 0o777)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        os.chmod(dp, 0o777)
        for d in dirnames:
            p = dp / d
            if not p.is_symlink():
                os.chmod(p, 0o777)
        for f in filenames:
            p = dp / f
            if not p.is_symlink():
                mode = p.stat().st_mode
                os.chmod(p, 0o777 if (mode & 0o111) else 0o666)


def _run_contestant_process(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_seconds: Optional[float],
    log_path: Path,
    docker_cleanup: Optional[Tuple[str, str]] = None,
) -> Tuple[str, Optional[int], float, str]:
    t0 = time.monotonic()
    proc: Optional[subprocess.Popen[bytes]] = None
    out_reader: Optional[_BoundedStreamTail] = None
    err_reader: Optional[_BoundedStreamTail] = None
    try:
        proc = subprocess.Popen(
            list(cmd),
            cwd=str(cwd),
            env=dict(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        assert proc.stdout is not None and proc.stderr is not None
        out_reader = _BoundedStreamTail(proc.stdout)
        err_reader = _BoundedStreamTail(proc.stderr)
        out_reader.start()
        err_reader.start()
        try:
            rc = proc.wait(timeout=timeout_seconds)
            elapsed = time.monotonic() - t0
            _kill_pg_safe(proc)
            out_reader.join(timeout=1.0)
            err_reader.join(timeout=1.0)
            out_s = out_reader.text()
            err_s = err_reader.text()
            _atomic_write_text(
                log_path,
                f"# exit_code={rc} elapsed={elapsed:.2f}s\n\n=== STDOUT ===\n{out_s}\n\n=== STDERR ===\n{err_s}\n",
            )
            tail = (err_s or out_s).strip()[-800:]
            return ("OK" if rc == 0 else "NONZERO"), rc, elapsed, tail
        except subprocess.TimeoutExpired:
            elapsed = time.monotonic() - t0
            _kill_pg_safe(proc)
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            out_reader.join(timeout=1.0)
            err_reader.join(timeout=1.0)
            out_s = out_reader.text()
            err_s = err_reader.text()
            _atomic_write_text(
                log_path,
                f"# TIMEOUT after {elapsed:.2f}s (limit={timeout_seconds}s)\n\n=== STDOUT ===\n{out_s}\n\n=== STDERR ===\n{err_s}\n",
            )
            tail = (err_s or out_s).strip()[-800:]
            return "TIMEOUT", None, elapsed, tail
    except OSError as exc:
        elapsed = time.monotonic() - t0
        _atomic_write_text(log_path, f"# OS_ERROR: {exc}\n")
        return "OS_ERROR", None, elapsed, str(exc)
    finally:
        if proc is not None:
            _kill_pg_safe(proc)
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
        if docker_cleanup is not None:
            cleanup_docker_container_by_bin(docker_cleanup[0], docker_cleanup[1])
        if out_reader is not None:
            out_reader.join(timeout=0.2)
        if err_reader is not None:
            err_reader.join(timeout=0.2)


_MAX_USAGE_FILE_BYTES = 64 * 1024
_USAGE_INT_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "total_tokens",
    "steps",
    "sessions",
    "api_calls",
)


def _read_optional_usage_file(path: Path) -> Optional[Dict[str, Any]]:
    """Read and validate an optional contestant usage JSON sidecar safely (fail-open to None)."""
    try:
        if _has_symlink_component(path) or not path.is_file():
            return None
        if path.stat().st_size > _MAX_USAGE_FILE_BYTES:
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        cleaned: Dict[str, Any] = {}
        for key in _USAGE_INT_FIELDS:
            val = raw.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                cleaned[key] = val
        cost = raw.get("cost_usd")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0:
            cleaned["cost_usd"] = round(float(cost), 6)
        source = raw.get("source")
        if isinstance(source, str) and source.strip():
            cleaned["source"] = source.strip()[:64]
        if "total_tokens" not in cleaned and ("input_tokens" in cleaned or "output_tokens" in cleaned):
            cleaned["total_tokens"] = (
                cleaned.get("input_tokens", 0)
                + cleaned.get("output_tokens", 0)
                + cleaned.get("cache_read_tokens", 0)
                + cleaned.get("cache_write_tokens", 0)
            )
        return cleaned or None
    except Exception:
        return None


def _escape_md_cell(val: Any) -> str:
    s = str(val if val is not None else "")
    return s.replace("\\", "\\\\").replace("|", "\\|").replace("`", "\\`").replace("\r", " ").replace("\n", " ")


def _render_track_table(title: str, tracks_obj: Mapping[str, Any]) -> List[str]:
    lines = [
        "",
        f"## {title}",
        "",
        "| Track | View | Tasks | Families | Macro Score | Micro Score | PASS | FAIL | INVALID | INCONCLUSIVE |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for tr_name, tr_data in sorted(tracks_obj.items()):
        for view_key, view_label in (("full_snapshot", "Full"), ("post_cutoff", "Post-Cutoff")):
            vw = tr_data.get(view_key)
            if not isinstance(vw, dict):
                continue
            vc = vw.get("verdict_counts", {})
            macro = vw.get("family_macro_avg")
            micro = vw.get("micro_avg")
            macro_s = f"{macro * 100:.1f}%" if isinstance(macro, (int, float)) else "N/A"
            micro_s = f"{micro * 100:.1f}%" if isinstance(micro, (int, float)) else "N/A"
            lines.append(
                f"| `{_escape_md_cell(tr_name)}` | {view_label} | {vw.get('task_count', 0)} | {vw.get('family_count', 0)} | "
                f"{macro_s} | {micro_s} | {vc.get('PASS', 0)} | {vc.get('FAIL', 0)} | "
                f"{vc.get('INVALID', 0)} | {vc.get('INCONCLUSIVE', 0)} |"
            )

    return lines


def _render_leaderboard_tables(summary: Mapping[str, Any]) -> List[str]:
    if "baseline_full" not in summary:
        return _render_track_table("Track Summary (Family Macro-Average)", summary.get("tracks", {}))

    lines = []
    for key, title in (("active", "Active Leaderboard"), ("baseline_full", "Baseline Full Leaderboard")):
        view = summary[key]
        if key == summary["leaderboard_view"]:
            title += " (Primary View)"
        if not view["complete"]:
            lines.extend([
                "", f"## {title}", "",
                f"Incomplete: {len(view['missing_reports'])} of {view['expected_reports']} reports are missing. "
                "Full scores are unavailable until the historical reports are supplied.",
            ])
            continue
        tracks = {**view["by_track"], **view["joint"]}
        lines.extend(_render_track_table(title, {**tracks, "Overall": {"full_snapshot": view["overall"]}}))
    return lines


def render_leaderboards_markdown(summary: Mapping[str, Any]) -> str:
    """Render summary scores without making any assumptions about runner provenance."""
    return "\n".join(["# StateLogic-Bench Summary", *_render_leaderboard_tables(summary), ""])


def render_summary_markdown(
    summary: Mapping[str, Any],
    reports: Sequence[Mapping[str, Any]],
    contestant: ContestantSpec,
) -> str:
    """Render a clean, Markdown-injection-safe human-readable benchmark report."""
    runner_stats = summary.get("runner_stats")
    runner_iso = (
        runner_stats.get("runner_isolation_mode")
        if isinstance(runner_stats, Mapping) and runner_stats.get("runner_isolation_mode")
        else "local_host_runner"
    )
    elig_label = "true" if summary.get("official_eligible") is True else "false"
    lines: List[str] = [
        "# StateLogic-Bench Evaluation Report",
        "",
        f"- **Model**: `{_escape_md_cell(contestant.model)}`",
        f"- **Harness**: `{_escape_md_cell(contestant.harness)}` (`{_escape_md_cell(contestant.version)}`)",
        f"- **Knowledge Cutoff**: `{_escape_md_cell(contestant.knowledge_cutoff or 'not specified')}`",
        f"- **Summary Scope**: `{_escape_md_cell(summary.get('summary_scope'))}` (Snapshot: `{_escape_md_cell(summary.get('snapshot_version') or 'local')}`)",
        f"- **Runner Isolation**: `{_escape_md_cell(runner_iso)}` (`official_eligible={elig_label}`)",
        f"- **Total Reports**: `{summary.get('total_reports', len(reports))}`",
    ]
    if isinstance(runner_stats, Mapping) and "contestant_timeout_seconds" in runner_stats:
        cap = runner_stats["contestant_timeout_seconds"]
        cap_label = "disabled" if cap is None else f"{cap}s"
        lines.append(f"- **Contestant Wall-Clock Cap**: `{_escape_md_cell(cap_label)}` (separate from grader limits)")
    res_usage = summary.get("resource_usage") if isinstance(summary.get("resource_usage"), Mapping) else {}
    wall_stats = res_usage.get("wall_seconds") if isinstance(res_usage.get("wall_seconds"), Mapping) else {}
    tok_stats = res_usage.get("tokens") if isinstance(res_usage.get("tokens"), Mapping) else {}
    if wall_stats.get("reported_items"):
        lines.append(
            f"- **Contestant Wall Time**: `{wall_stats['total']:.1f}s` total "
            f"(`{wall_stats['mean']:.1f}s` mean, `{wall_stats['median']:.1f}s` median across {wall_stats['reported_items']} items)"
        )
    if tok_stats.get("reported_items") and tok_stats.get("total_tokens") is not None:
        tok_line = (
            f"- **Token Usage**: `{tok_stats['total_tokens']:,}` total "
            f"(`{tok_stats['mean_tokens']:,.0f}` mean across {tok_stats['reported_items']} items)"
        )
        if tok_stats.get("input_tokens") is not None or tok_stats.get("output_tokens") is not None:
            tok_line += (
                f" — in: `{tok_stats.get('input_tokens') or 0:,}`, "
                f"out: `{tok_stats.get('output_tokens') or 0:,}`, "
                f"cache_read: `{tok_stats.get('cache_read_tokens') or 0:,}`"
            )
        lines.append(tok_line)

    lines.extend(_render_leaderboard_tables(summary))

    lines.extend(
        [
            "",
            "## Per-Task Breakdown",
            "",
            "| Track | Task ID | Quadrant | Tier | Verdict | Coverage | Contestant Time | Tokens | Error / Counterexample Summary |",
            "| :--- | :--- | :--- | ---: | :--- | :--- | ---: | ---: | :--- |",
        ]
    )
    for rep in sorted(reports, key=lambda r: (str(r.get("track", "")), str(r.get("task_id", "")))):
        tr = rep.get("track", "")
        if tr == "C" and (profile := rep.get("http_profile") or rep.get("program_profile") or rep.get("profile")):
            tr = f"C/{profile}"
        cov = ", ".join(rep.get("coverage", [])) or "-"
        rmeta = rep.get("runner_meta") or {}
        t_sec = rmeta.get("contestant_wall_seconds")
        t_str = f"{t_sec:.1f}s" if isinstance(t_sec, (int, float)) else "-"
        if rmeta.get("cached"):
            t_str += " (cached)"
        tu = rmeta.get("token_usage") if isinstance(rmeta.get("token_usage"), Mapping) else None
        tok_total = tu.get("total_tokens") if tu else None
        tok_str = f"{tok_total:,}" if isinstance(tok_total, int) else "-"
        err_note = ""
        if rep.get("verdict") != "PASS":
            ek = _escape_md_cell(rep.get("error_kind") or rep.get("termination_reason") or "")
            em = _escape_md_cell(rep.get("error_message") or rep.get("error") or "")
            if len(em) > 120:
                em = em[:117] + "..."
            err_note = f"`{ek}`: {em}" if em else f"`{ek}`"
        lines.append(
            f"| `{_escape_md_cell(tr)}` | `{_escape_md_cell(rep.get('task_id'))}` | "
            f"`{_escape_md_cell(rep.get('quadrant'))}` | T{rep.get('tier')} | "
            f"**{_escape_md_cell(rep.get('verdict'))}** | `{_escape_md_cell(cov)}` | {t_str} | {tok_str} | {err_note or '-'} |"
        )
    lines.append("")
    return "\n".join(lines)


def run_benchmark_suite(
    contestant: ContestantSpec,
    config: SuiteRunConfig,
    *,
    progress_callback: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Execute a decoupled, resumable benchmark run and write summary JSON + Markdown."""
    if config.require_official and not config.is_official_runner_mode:
        raise ValueError(
            "`slb run` invokes the contestant command on the local grader host (`runner_isolation_mode='local_host_runner'`) "
            "and is ineligible for `--require-official` unless BOTH `--contestant-sandbox docker` and `--sandbox docker` "
            "use hardened official isolation."
        )

    if config.out_dir.is_symlink():
        raise ValueError(f"Refusing symlinked runner output directory: {config.out_dir}")
    out_root = config.out_dir.resolve()
    out_metadata: Dict[str, Any] = {}
    if any(out_root.is_relative_to(root) for root in (Path("/tmp"), Path("/private/tmp"))):
        print(f"Warning: --out resolves to temporary storage ({str(out_root)!r}); "
              "results may be lost. Use a persistent output directory.", file=sys.stderr)
        out_metadata["ephemeral_out_warning"] = True
    tasks_root = config.tasks_dir.resolve()
    if _paths_overlap(out_root, tasks_root):
        raise ValueError(f"Runner out_dir ({out_root}) must not overlap private tasks_dir ({tasks_root})")
    for host_mount, _dst in config.contestant_sandbox.extra_ro_mounts:
        mp = Path(host_mount)
        if mp.is_symlink():
            raise ValueError(f"Refusing symlinked contestant extra mount: {mp}")
        mp_res = mp.resolve()
        if not mp_res.exists():
            raise FileNotFoundError(f"Contestant extra mount does not exist: {mp}")
        if _paths_overlap(mp_res, tasks_root) or _paths_overlap(mp_res, out_root):
            raise ValueError(
                f"Contestant extra mount ({mp_res}) must not overlap private tasks_dir ({tasks_root}) or out_dir ({out_root})"
            )
    if config.contestant_sandbox.mode == "docker" and not config.dry_run:
        ok, detail = check_docker_available(config.contestant_sandbox)  # type: ignore[arg-type]
        if not ok:
            raise RuntimeError(f"Contestant Docker sandbox unavailable: {detail}")
    if config.require_official and not config.dry_run:
        ok_g, detail_g = check_docker_available(config.sandbox)
        if not ok_g:
            raise RuntimeError(f"Grader Docker sandbox unavailable: {detail_g}")
    cache_from_roots = _resolve_cache_from_dirs(config.cache_from_dirs, out_root)
    for ext_root in cache_from_roots:
        if _paths_overlap(ext_root, tasks_root):
            raise ValueError(f"Runner cache_from dir ({ext_root}) must not overlap private tasks_dir ({tasks_root})")

    items, snapshot, is_full_snapshot_slice = _discover_scheduled_items(config)
    if config.track_a_joint and (
        {i.task_id for i in items if i.track == "A1"} != {i.task_id for i in items if i.track == "A2"}
    ):
        raise ValueError("--track-a-joint requires paired A1 and A2 tasks")
    if (
        config.sandbox.mode == "local"
        and not config.sandbox_explicit
        and any(it.track == "A1" and it.a1_mode == "exec_repro" for it in items)
    ):
        raise ValueError(
            "Scheduled Track A1 exec_repro task(s) execute candidate test code and require explicit "
            "--sandbox docker (recommended) or --sandbox local (trusted host opt-in)"
        )
    contestant_fp = contestant.fingerprint()

    def _log(msg: str) -> None:
        if progress_callback is not None:
            progress_callback(msg)

    if config.dry_run:
        plan_items: List[Dict[str, Any]] = []
        local_hits = 0
        external_hits = 0
        would_run = 0
        for idx, item in enumerate(items, start=1):
            tkey = _track_folder_key(item.track, item.profile)
            policy_digest = _compute_cache_policy_digest(contestant, config, item)
            cached_rep, cache_src, status = _lookup_cached_report(
                out_root, cache_from_roots, tkey, item, policy_digest, config
            )
            if cached_rep is not None:
                if status == "CACHED":
                    local_hits += 1
                else:
                    external_hits += 1
                assert cache_src is not None
                replay = _plan_replay(item, cached_rep, cache_src, config, out_root, cache_from_roots)
                stale = replay.stale or any(step.stale for step in replay.joint)
                needs_grade = stale or bool(replay.digest and replay.regrade_profiles)
                reason = "VERIFIER_REVISION" if stale else "MISSING_PROFILE_GRADE"
                plan_items.append(
                    {
                        "track": item.track,
                        "task_id": item.task_id,
                        "profile": item.profile,
                        "action": "REGRADE" if needs_grade else status,
                        "reason": reason if needs_grade else "CACHE_HIT",
                        "verdict": None if needs_grade else cached_rep.get("verdict"),
                        "cache_source": str(cache_src) if cache_src is not None else None,
                    }
                )
                if replay.joint:
                    plan_items[-1]["regrade_profiles"] = replay.regrade_profiles if needs_grade else []
                label = plan_items[-1]["action"]
                _log(f"[{idx}/{len(items)}] {label:<15s} {tkey}:{item.task_id} -> {plan_items[-1]['verdict']}")
            else:
                would_run += 1
                plan_items.append(
                    {
                        "track": item.track,
                        "task_id": item.task_id,
                        "profile": item.profile,
                        "action": "RUN",
                        "reason": status,
                        "verdict": None,
                        "cache_source": None,
                    }
                )
                _log(f"[{idx}/{len(items)}] WOULD_RUN       {tkey}:{item.task_id} ({status})")
        total_hits = local_hits + external_hits
        _log(
            f"DRY-RUN SUMMARY: {len(items)} scheduled | {total_hits} cached "
            f"({local_hits} local, {external_hits} external) | {would_run} would execute"
        )
        return {
            "dry_run": True,
            **out_metadata,
            "snapshot_version": snapshot.snapshot_version if snapshot is not None else None,
            "snapshot_sha256": snapshot.snapshot_sha256 if snapshot is not None else None,
            "contestant": contestant.to_dict(),
            "scheduled_items": len(items),
            "cache_hits": total_hits,
            "local_cache_hits": local_hits,
            "external_cache_hits": external_hits,
            "would_execute_items": would_run,
            "cache_from_dirs": [str(p) for p in cache_from_roots],
            "items": plan_items,
        }

    out_root.mkdir(parents=True, exist_ok=True)

    reports: List[Dict[str, Any]] = []
    cache_hits = 0
    external_cache_hits = 0
    executed_count = 0

    for idx, item in enumerate(items, start=1):
        tkey = _track_folder_key(item.track, item.profile)
        item_priv_subdir: Optional[str] = None
        item_pre_priv_digest: Optional[str] = None
        if item.task_format in (_V2_DESIGN_KERNEL, _V2_CLI_DAEMON):
            from slb._plugin_loader import compute_private_plugins_digest

            item_priv_subdir = "design_kernels" if item.task_format == _V2_DESIGN_KERNEL else "program_services"
            item_pre_priv_digest = compute_private_plugins_digest(item_priv_subdir)
        policy_digest = _compute_cache_policy_digest(contestant, config, item)
        report_path = _ensure_safe_subpath(out_root, out_root / "reports" / tkey / f"{item.task_id}.report.json")
        cached_rep, cache_src, cache_status = _lookup_cached_report(
            out_root, cache_from_roots, tkey, item, policy_digest, config
        )
        if cached_rep is not None:
            _verify_item_content(item)
            assert cache_src is not None
            replay = _plan_replay(item, cached_rep, cache_src, config, out_root, cache_from_roots)
            cached_rep = dict(cached_rep)
            prior = cached_rep["runner_meta"]
            if replay.stale:
                rmeta = _generation_meta(prior)
                rmeta["cache_policy_digest"] = policy_digest
                rmeta["sandbox_isolation_mode"] = _grading_isolation_mode(item, config.sandbox)
                if "log_path" in prior:
                    rmeta["log_path"] = prior["log_path"]
            else:
                rmeta = dict(prior)
            rmeta["cached"] = True
            rmeta["contestant_timeout_seconds"] = config.contestant_timeout_seconds
            if cache_status == "CACHED_EXTERNAL" and cache_src is not None:
                rmeta["cache_source"] = str(cache_src)
                _copy_external_submission_if_present(cache_src, out_root, tkey, item.task_id)
                external_cache_hits += 1
            if replay.stale:
                assert replay.digest is not None
                rmeta["regraded_from_revision"] = cached_rep.get("verifier_revision", 1)
                cached_rep = _regrade_saved(
                    item, replay.artifact, replay.digest, config.sandbox,
                    cached_rep["official_eligible"], seed=replay.seed,
                )
                cache_status = "REGRADED"
            cached_rep["runner_meta"] = rmeta
            if cache_status in ("CACHED_EXTERNAL", "REGRADED"):
                _atomic_write_json(report_path, cached_rep)
            reports.append(cached_rep)
            if replay.joint:
                reports.extend(_remaining_c_profiles(cached_rep, replay.artifact, config, out_root, replay.joint))
                if replay.regrade_profiles and cached_rep.get("submission_sha256"):
                    cache_status = "REGRADED"
            cache_hits += 1
            _log(f"[{idx}/{len(items)}] {cache_status:<15s} {tkey}:{item.task_id} -> {cached_rep.get('verdict')}")
            continue

        executed_count += 1
        _log(f"[{idx}/{len(items)}] RUNNING {tkey}:{item.task_id} ...")

        export_parent = _ensure_safe_subpath(out_root, out_root / "exports" / tkey)
        export_task_dir = _ensure_safe_subpath(out_root, export_parent / item.task_id)
        if export_task_dir.exists():
            shutil.rmtree(export_task_dir)
        export_parent.mkdir(parents=True, exist_ok=True)

        if item.task_format is not None:
            _verify_item_content(item)
            _export_v2_task(
                item.task_dir,
                export_parent,
                item.task_format,
                item.task_id,
                item.track,
                allow_private_anchor=config.include_private_anchors,
            )
        elif item.track == "A2":
            export_a2_task(item.task_dir, export_parent)
        else:
            raise ValueError(f"Unsupported legacy task format for {item.task_id!r}")

        sub_dir = _ensure_safe_subpath(out_root, out_root / "submissions" / tkey / item.task_id)
        if sub_dir.exists():
            shutil.rmtree(sub_dir)
        sub_dir.mkdir(parents=True, exist_ok=True)
        sub_name = _submission_filename(item.track, config.track_c_lang, item.task_format, item.language)
        output_path = _ensure_safe_subpath(out_root, sub_dir / sub_name)
        log_path = _ensure_safe_subpath(out_root, out_root / "logs" / tkey / f"{item.task_id}.log")
        usage_path = _ensure_safe_subpath(out_root, out_root / "usage" / tkey / f"{item.task_id}.usage.json")
        if usage_path.exists() and not usage_path.is_symlink():
            usage_path.unlink(missing_ok=True)
        usage_path.parent.mkdir(parents=True, exist_ok=True)

        prompt_name = _prompt_filename(item)
        container_symlink_violation = False
        if config.contestant_sandbox.mode == "docker":
            staging_base = resolve_docker_staging_root(config.contestant_sandbox)  # type: ignore[arg-type]
            stage_root = Path(tempfile.mkdtemp(prefix="slb-contestant-", dir=str(staging_base) if staging_base else None))
            try:
                stage_export = stage_root / "export"
                stage_out = stage_root / "out"
                stage_usage = stage_root / "usage"
                shutil.copytree(export_task_dir, stage_export, symlinks=True)
                stage_out.mkdir(parents=True, exist_ok=True)
                stage_usage.mkdir(parents=True, exist_ok=True)
                _chmod_world_writable_tree(stage_export)
                os.chmod(stage_out, 0o777)
                os.chmod(stage_usage, 0o777)

                c_export = "/workspace/export"
                c_output = f"/workspace/out/{sub_name}"
                c_usage = f"/workspace/usage/{item.task_id}.usage.json"
                c_placeholders = {
                    "export_dir": c_export,
                    "task_id": item.task_id,
                    "track": item.track,
                    "profile": item.profile or "",
                    "output_path": c_output,
                    "usage_path": c_usage,
                    "prompt_file": f"{c_export}/{prompt_name}",
                    "work_dir": "/workspace/out",
                }
                inner_cmd = _render_command_template(contestant.command_template, c_placeholders)
                c_env = {
                    "SLB_TASK_ID": item.task_id,
                    "SLB_TRACK": item.track,
                    "SLB_PROFILE": item.profile or "",
                    "SLB_EXPORT_DIR": c_export,
                    "SLB_OUTPUT_PATH": c_output,
                    "SLB_USAGE_PATH": c_usage,
                    "SLB_CONTESTANT_MODEL": contestant.model,
                    "SLB_CONTESTANT_HARNESS": contestant.harness,
                }
                cname = generate_container_name("slb-contestant")
                docker_cmd, docker_env = build_contestant_docker_run_command(
                    config.contestant_sandbox,
                    inner_cmd,
                    export_dir=stage_export,
                    out_dir=stage_out,
                    usage_dir=stage_usage,
                    env=c_env,
                    container_name=cname,
                )
                outcome, rc, wall_s, err_tail = _run_contestant_process(
                    docker_cmd,
                    cwd=stage_root,
                    env=docker_env,
                    timeout_seconds=config.contestant_timeout_seconds,
                    log_path=log_path,
                    docker_cleanup=(config.contestant_sandbox.docker_bin, cname),
                )
                staged_output = stage_out / sub_name
                staged_usage = stage_usage / f"{item.task_id}.usage.json"
                if _contains_any_symlink(stage_out):
                    container_symlink_violation = True
                elif staged_output.exists():
                    if staged_output.is_dir():
                        shutil.copytree(staged_output, output_path, symlinks=False)
                    elif staged_output.is_file():
                        shutil.copyfile(staged_output, output_path)
                if not _contains_any_symlink(stage_usage) and staged_usage.is_file():
                    shutil.copyfile(staged_usage, usage_path)
            finally:
                shutil.rmtree(stage_root, ignore_errors=True)
        else:
            placeholders = {
                "export_dir": str(export_task_dir),
                "task_id": item.task_id,
                "track": item.track,
                "profile": item.profile or "",
                "output_path": str(output_path),
                "usage_path": str(usage_path),
                "prompt_file": str(export_task_dir / prompt_name),
                "work_dir": str(sub_dir),
            }
            cmd = _render_command_template(contestant.command_template, placeholders)

            proc_env = dict(os.environ)
            proc_env.update(
                {
                    "SLB_TASK_ID": item.task_id,
                    "SLB_TRACK": item.track,
                    "SLB_PROFILE": item.profile or "",
                    "SLB_EXPORT_DIR": str(export_task_dir),
                    "SLB_OUTPUT_PATH": str(output_path),
                    "SLB_USAGE_PATH": str(usage_path),
                    "SLB_CONTESTANT_MODEL": contestant.model,
                    "SLB_CONTESTANT_HARNESS": contestant.harness,
                }
            )

            outcome, rc, wall_s, err_tail = _run_contestant_process(
                cmd,
                cwd=export_task_dir,
                env=proc_env,
                timeout_seconds=config.contestant_timeout_seconds,
                log_path=log_path,
            )

        if item.task_format is not None:
            # Check private bundle integrity before invoking any v2 rules on
            # artifacts, even if the contestant harness failed to complete.
            _verify_item_content(item)

        # Fail-closed outcome handling: NEVER grade residual artifacts from timed-out or failed runs!
        if outcome == "TIMEOUT":
            rep = _synthesize_runner_failure_report(
                item,
                verdict=Verdict.FAIL,
                termination_reason=TerminationReason.CANDIDATE_DEADLINE_VIOLATION,
                error_kind="CONTESTANT_WALL_TIMEOUT",
                error_message=f"Contestant command exceeded wall-clock cap of {config.contestant_timeout_seconds}s: {err_tail}",
                candidate_path=output_path,
                sandbox=config.sandbox,
                official_eligible=config.is_official_runner_mode,
            )
        elif outcome in ("NONZERO", "OS_ERROR"):
            rep = _synthesize_runner_failure_report(
                item,
                verdict=Verdict.INCONCLUSIVE,
                termination_reason=TerminationReason.INFRA_ERROR,
                error_kind="CONTESTANT_HARNESS_ERROR",
                error_message=f"Contestant command failed ({outcome}, rc={rc}): {err_tail}",
                candidate_path=output_path,
                sandbox=config.sandbox,
                official_eligible=False,
            )
        elif (container_symlink_violation or _has_symlink_component(output_path)
              or (item.track == "C" and _contains_any_symlink(output_path))):
            rep = _synthesize_runner_failure_report(
                item,
                verdict=Verdict.INVALID,
                termination_reason=TerminationReason.COMPLETED,
                error_kind="SYMLINK_SUBMISSION_FORBIDDEN",
                error_message=f"Contestant submission path contains a symlink: {output_path}",
                candidate_path=output_path,
                sandbox=config.sandbox,
                official_eligible=config.is_official_runner_mode,
            )
        elif item.task_format == _V2_CLI_DAEMON and (not output_path.exists() or not output_path.is_dir()):
            rep = _synthesize_runner_failure_report(
                item,
                verdict=Verdict.INVALID,
                termination_reason=TerminationReason.COMPLETED,
                error_kind="NON_DIR_SUBMISSION_FORBIDDEN",
                error_message=f"Contestant must submit a workspace directory at {output_path}",
                candidate_path=output_path,
                sandbox=config.sandbox,
                official_eligible=config.is_official_runner_mode,
            )
        elif (
            item.task_format is not None
            and item.task_format != _V2_CLI_DAEMON
            and not output_path.is_file()
        ):
            rep = _synthesize_runner_failure_report(
                item,
                verdict=Verdict.INVALID,
                termination_reason=TerminationReason.COMPLETED,
                error_kind="NON_FILE_SUBMISSION_FORBIDDEN",
                error_message=f"Contestant must submit a regular file at {output_path}",
                candidate_path=output_path,
                sandbox=config.sandbox,
                official_eligible=config.is_official_runner_mode,
            )
        else:
            submitted = _submission_digest(output_path) if item.track == "C" and output_path.exists() else None
            if item.task_format is not None:
                rep = _grade_v2_item(item, output_path, config.sandbox)
            elif item.track == "A2":
                rep = grade_a2_patch(item.task_dir, output_path, sandbox=config.sandbox)
            else:
                raise ValueError(f"Unsupported legacy task format for {item.task_id!r}")
            if submitted is not None:
                if _submission_digest(output_path) != submitted:
                    raise ValueError(f"Track C submission changed while grading: {item.task_id}")
                rep["submission_sha256"] = submitted
            # Re-verify task bundle (and active private plugins) did not mutate between policy hash and post-grading
            rep["content_sha256"] = _verify_item_content(item)
            if item_priv_subdir is not None:
                from slb._plugin_loader import compute_private_plugins_digest

                post_priv_digest = compute_private_plugins_digest(item_priv_subdir)
                if post_priv_digest != item_pre_priv_digest:
                    raise ValueError(
                        f"Private plugin directory for {item_priv_subdir!r} mutated during run of {item.task_id!r}"
                    )
            if not config.is_official_runner_mode:
                rep["official_eligible"] = False
            elif item.track == "A1":
                if "official_eligible" in rep:
                    rep["official_eligible"] = bool(rep["official_eligible"])
                else:
                    rep["official_eligible"] = (
                        rep.get("termination_reason") != TerminationReason.INFRA_ERROR.value
                        and not rep.get("policy_overridden")
                    )

        if item.task_format is not None:
            rep["task_format"] = item.task_format
            rep.setdefault("isolation_mode", _grading_isolation_mode(item, config.sandbox))

        token_usage = _read_optional_usage_file(usage_path)
        rmeta: Dict[str, Any] = {
            "runner_isolation_mode": config.runner_isolation_mode,
            "cache_policy_digest": policy_digest,
            "contestant_fingerprint": contestant_fp,
            "contestant_model": contestant.model,
            "contestant_harness": contestant.harness,
            "contestant_version": contestant.version,
            "contestant_outcome": outcome,
            "contestant_exit_code": rc,
            "contestant_wall_seconds": round(wall_s, 3),
            "contestant_timeout_seconds": config.contestant_timeout_seconds,
            "sandbox_isolation_mode": _grading_isolation_mode(item, config.sandbox),
            "log_path": str(log_path.relative_to(out_root)),
            "cached": False,
        }
        if config.contestant_sandbox.mode != "local":
            rmeta["contestant_sandbox_isolation_mode"] = config.contestant_sandbox.isolation_mode
        if token_usage is not None:
            rmeta["token_usage"] = token_usage
        rep["runner_meta"] = rmeta
        _atomic_write_json(report_path, rep)
        reports.append(rep)
        if config.track_c_joint and item.track == "C":
            joint = _plan_c_profiles(rep, item, config, out_root, None)
            reports.extend(_remaining_c_profiles(rep, output_path, config, out_root, joint))
        _log(
            f"[{idx}/{len(items)}] DONE    {tkey}:{item.task_id} -> {rep.get('verdict')} "
            f"({wall_s:.1f}s, {rep.get('error_kind') or 'ok'})"
        )

        if not config.keep_exports and export_task_dir.exists():
            shutil.rmtree(export_task_dir, ignore_errors=True)

    # Summarize results using authoritative aggregator
    scoring_snapshot = snapshot if is_full_snapshot_slice else None
    summary = summarize_reports(
        reports,
        knowledge_cutoff=contestant.knowledge_cutoff,
        model=contestant.model,
        harness=contestant.harness,
        snapshot_version=snapshot.snapshot_version if snapshot is not None else None,
        snapshot=scoring_snapshot,
        tracks_filter=config.tracks,
        include_private_anchors=config.include_private_anchors,
        include_retired=config.include_retired,
        require_content_digest=(scoring_snapshot is not None),
        require_official=config.require_official,
        track_a_joint=config.track_a_joint,
        track_c_joint_profiles=DEFAULT_TRACK_C_JOINT_PROFILES if config.track_c_joint else None,
    )
    summary["snapshot_sha256"] = snapshot.snapshot_sha256 if snapshot is not None else None
    summary["contestant"] = contestant.to_dict()
    summary["official_eligible"] = (
        config.is_official_runner_mode
        and bool(reports)
        and all(r.get("official_eligible") is True for r in reports)
    )
    summary["runner_stats"] = {
        "runner_isolation_mode": config.runner_isolation_mode,
        **out_metadata,
        "scheduled_items": len(items),
        "executed_items": executed_count,
        "cache_hits": cache_hits,
        "external_cache_hits": external_cache_hits,
        "contestant_timeout_seconds": config.contestant_timeout_seconds,
        "sandbox": config.sandbox.to_dict(),
        "contestant_sandbox": config.contestant_sandbox.to_dict(),
    }

    _atomic_write_json(out_root / "summary.json", summary)
    md = render_summary_markdown(summary, reports, contestant)
    _atomic_write_text(out_root / "summary.md", md)
    return summary
