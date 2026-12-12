"""Track C v2.2: multi-file, multi-language CLI & daemon service exporter and grader (`v2_cli_daemon`).

Breaks out of the single-file Python HTTP+SQLite mold to grade real multi-file
TypeScript, Rust, Go, and Python CLI tools, storage/sync utilities, and daemons
across `functional`, `concurrent`, and real `SIGKILL` `crash_recovery` profiles.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

if TYPE_CHECKING:
    from slb.sandbox import SandboxConfig

_PROFILES = ("functional", "concurrent", "crash_recovery")
_SUPPORTED_LANGUAGES = frozenset({"python", "typescript", "rust", "go"})
_SKIP_EXPORT_DIRS = frozenset({"target", "node_modules", "__pycache__", ".git", ".pytest_cache"})


def _wall_budget(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError("max_wall_seconds must be a finite positive number")
    return float(value)


def _bundle_file(root: Path, relative: str) -> Path:
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f"refusing symlink in task bundle: {relative}")
    if not path.is_file():
        raise ValueError(f"missing task file: {relative}")
    return path


def _bundle_dir(root: Path, relative: str) -> Path:
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f"refusing symlink in task bundle: {relative}")
    if not path.is_dir():
        raise ValueError(f"missing task directory: {relative}")
    return path


def _copy_tree_safe(src: Path, dst: Path) -> None:
    """Copy a regular file tree safely without following symlinks or copying build artifacts."""
    for root, dirs, files in os.walk(src, followlinks=False):
        root_p = Path(root)
        rel_dir = root_p.relative_to(src)
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_EXPORT_DIRS)
        for d in list(dirs):
            if (root_p / d).is_symlink():
                raise ValueError(f"Refusing symlink directory in bundle/candidate: {rel_dir / d}")
        target_dir = dst / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for fname in sorted(files):
            src_file = root_p / fname
            if src_file.is_symlink() or not src_file.is_file():
                raise ValueError(f"Expected a regular non-symlinked file in bundle/candidate: {rel_dir / fname}")
            shutil.copy2(src_file, target_dir / fname)


@dataclass(frozen=True)
class ProgramServiceTaskBundle:
    task_dir: Path
    task_format: str
    track: str
    task_id: str
    language: str
    origin_date: str
    family: str
    tier: int
    quadrant: str
    program_service_spec: str
    required_profiles: tuple[str, ...]
    max_wall_seconds: float
    private_anchor: bool

    @classmethod
    def load(cls, task_dir: Path) -> ProgramServiceTaskBundle:
        from slb.core import parse_json_str
        from slb.scoring import parse_strict_iso_date

        root = Path(task_dir)
        if not root.is_dir() or root.is_symlink():
            raise ValueError(f"expected a task directory, got {root}")
        root = root.resolve()
        meta = parse_json_str(_bundle_file(root, "task.json").read_text(encoding="utf-8"))

        def text(field: str) -> str:
            value = meta.get(field)
            if not isinstance(value, str) or not value or value.strip() != value:
                raise ValueError(f"task field {field!r} must be a canonical nonempty string")
            return value

        if meta.get("task_format") != "v2_cli_daemon" or meta.get("track") != "C":
            raise ValueError("expected task_format='v2_cli_daemon' and track='C'")
        language = text("language")
        if language not in _SUPPORTED_LANGUAGES:
            raise ValueError(f"unsupported language {language!r}; expected one of {sorted(_SUPPORTED_LANGUAGES)}")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", text("task_id")):
            raise ValueError("invalid task_id")
        parse_strict_iso_date(text("origin_date"), "task origin_date")
        if meta.get("required_profiles") != list(_PROFILES):
            raise ValueError(f"required_profiles must be {list(_PROFILES)!r}")
        if type(meta.get("tier")) is not int or meta["tier"] not in {1, 2, 3}:
            raise ValueError("tier must be 1, 2 or 3")
        if not isinstance(meta.get("private_anchor"), bool):
            raise ValueError("private_anchor must be a boolean")
        _bundle_file(root, "intent.md")
        _bundle_dir(root, "starter")
        return cls(
            root,
            meta["task_format"],
            meta["track"],
            text("task_id"),
            language,
            text("origin_date"),
            text("family"),
            meta["tier"],
            text("quadrant"),
            text("program_service_spec"),
            _PROFILES,
            _wall_budget(meta.get("max_wall_seconds")),
            meta["private_anchor"],
        )

    def verifier_revision(self, profile: str) -> int:
        """Version the grading contract separately from the immutable task and contestant request."""
        from slb.program_services import get_program_service

        spec = get_program_service(self.program_service_spec)
        return getattr(spec, "profile_revisions", {}).get(profile, 1)

    def public_metadata(self) -> dict[str, Any]:
        return {
            "task_format": self.task_format,
            "track": self.track,
            "task_id": self.task_id,
            "language": self.language,
            "origin_date": self.origin_date,
            "family": self.family,
            "tier": self.tier,
            "quadrant": self.quadrant,
            "required_profiles": list(self.required_profiles),
            "spec_file": "intent.md",
        }


def export_program_service_task(task_dir: Path, out_dir: Path, *, allow_private_anchor: bool = False) -> dict[str, Any]:
    """Export intent.md, task_public.json, and the entire multi-file starter tree."""
    task = ProgramServiceTaskBundle.load(task_dir)
    if task.private_anchor and not allow_private_anchor:
        raise ValueError("cannot export a private anchor")
    out = Path(out_dir)
    if out.is_symlink():
        raise ValueError("refusing a symlink export directory")
    if out.resolve().is_relative_to(task.task_dir):
        raise ValueError("export directory must be outside the task bundle")
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ValueError("export directory must be empty")

    public = task.public_metadata()
    _copy_tree_safe(task.task_dir / "starter", out)
    (out / "intent.md").write_bytes(_bundle_file(task.task_dir, "intent.md").read_bytes())
    (out / "task_public.json").write_text(json.dumps(public, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return public


class CandidateProgramError(RuntimeError):
    """Raised when a candidate fails to build or violates observable program behavior."""


class CandidateBuildError(CandidateProgramError):
    """The submitted program could not be built."""


class CandidateStartupError(CandidateProgramError):
    """The process exited or failed its readiness probe, including on restart."""


class _DeadlineExceeded(TimeoutError):
    pass


def _kill_proc_group(proc: subprocess.Popen[Any], timeout: float = 2.0) -> int:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return proc.wait(timeout=timeout)


class ProgramServiceContext:
    """Build, process lifecycle, concurrent execution, and SIGKILL crash-recovery harness."""

    def __init__(
        self,
        *,
        candidate_dir: Path,
        workdir: Path,
        language: str,
        deadline: float,
    ) -> None:
        self.candidate_dir = candidate_dir.resolve()
        self.workdir = workdir.resolve()
        self.language = language
        self.deadline = deadline
        self.checkpoints: list[str] = []
        self.details: dict[str, Any] = {}
        self._active_procs: list[subprocess.Popen[Any]] = []
        self._built_bin: Path | None = None

    def remaining(self) -> float:
        rem = self.deadline - time.monotonic()
        if rem <= 0:
            raise _DeadlineExceeded("candidate wall-clock budget exceeded")
        return rem

    def checkpoint(self, name: str) -> None:
        if name not in self.checkpoints:
            self.checkpoints.append(name)

    def _base_env(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        env: dict[str, str] = {}
        for key in (
            "PATH", "LANG", "LC_ALL", "HOME", "TMPDIR",
            "CARGO_HOME", "RUSTUP_HOME", "CARGO_NET_OFFLINE",
            "GOPATH", "GOCACHE", "GOMODCACHE", "GOCACHEPROG",
            "SLB_GOCACHE_RO", "SLB_GOCACHE_RW", "CGO_ENABLED",
            "GOTOOLCHAIN", "GOPROXY", "GOSUMDB",
        ):
            if key in os.environ:
                env[key] = os.environ[key]
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if extra:
            env.update(extra)
        return env

    def build_rust_binary(self, bin_name: str | None = None) -> Path:
        """Build a Rust Cargo candidate offline into an isolated target dir and return the binary path."""
        if self._built_bin is not None and self._built_bin.is_file():
            return self._built_bin
        target_dir = self.workdir / "_cargo_target"
        cmd = ["cargo", "build", "--offline", "--quiet"]
        if bin_name:
            cmd.extend(["--bin", bin_name])
        res = self.run_raw(cmd, cwd=self.candidate_dir, env={"CARGO_TARGET_DIR": str(target_dir)})
        if res.returncode != 0:
            raise CandidateBuildError(f"cargo build failed (rc={res.returncode}): {res.stderr[-2000:]}")
        debug_dir = target_dir / "debug"
        if bin_name:
            cand = debug_dir / bin_name
            if not cand.is_file():
                raise CandidateBuildError(f"Built Rust binary not found: {cand}")
            self._built_bin = cand
            return cand
        bins = [p for p in debug_dir.iterdir() if p.is_file() and os.access(p, os.X_OK) and not p.suffix]
        if len(bins) != 1:
            raise CandidateBuildError(f"Expected 1 Rust binary in {debug_dir}, found {[b.name for b in bins]}")
        self._built_bin = bins[0]
        return bins[0]

    def build_go_binary(self, out_name: str = "candidate_bin") -> Path:
        if self._built_bin is not None and self._built_bin.is_file():
            return self._built_bin
        out_bin = self.workdir / out_name
        res = self.run_raw(["go", "build", "-o", str(out_bin), "."], cwd=self.candidate_dir)
        if res.returncode != 0:
            raise CandidateBuildError(f"go build failed (rc={res.returncode}): {res.stderr[-2000:]}")
        self._built_bin = out_bin
        return out_bin

    def run_raw(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        limit = min(self.remaining(), timeout) if timeout is not None else self.remaining()
        proc = subprocess.Popen(
            list(argv),
            cwd=str(cwd or self.workdir),
            env=self._base_env(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        self._active_procs.append(proc)
        try:
            stdout, stderr = proc.communicate(timeout=limit)
            return subprocess.CompletedProcess(list(argv), proc.returncode, stdout, stderr)
        except subprocess.TimeoutExpired as exc:
            _kill_proc_group(proc)
            if self.deadline <= time.monotonic():
                raise _DeadlineExceeded(f"command timed out past wall budget: {argv[0]}") from exc
            raise CandidateProgramError(f"command timed out after {limit:.2f}s: {argv}") from exc
        finally:
            if proc.poll() is None:
                _kill_proc_group(proc)
            if proc in self._active_procs:
                self._active_procs.remove(proc)

    def spawn(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.Popen[str]:
        self.remaining()
        proc = subprocess.Popen(
            list(argv),
            cwd=str(cwd or self.workdir),
            env=self._base_env(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        self._active_procs.append(proc)
        return proc

    def sigkill(self, proc: subprocess.Popen[Any]) -> bool:
        """Return True only for a live process reaped with a verified SIGKILL status."""
        alive = proc.poll() is None
        try:
            status = _kill_proc_group(proc, min(2.0, max(0.0, self.deadline - time.monotonic())))
        except subprocess.TimeoutExpired as exc:
            # Leave the process registered for cleanup if the bounded wait failed.
            self.remaining()
            raise RuntimeError("could not reap candidate at the SIGKILL boundary") from exc
        if proc in self._active_procs:
            self._active_procs.remove(proc)
        return alive and status == -signal.SIGKILL

    def cleanup(self) -> list[str]:
        errors = []
        for proc in list(self._active_procs):
            try:
                _kill_proc_group(proc)
            except (OSError, subprocess.TimeoutExpired) as exc:
                errors.append(f"PID {proc.pid}: {exc}")
            else:
                self._active_procs.remove(proc)
        return errors


def _evaluate_profile(spec: Any, profile: str, ctx: ProgramServiceContext) -> dict[str, Any]:
    report: dict[str, Any] = {"verdict": "PASS", "termination_reason": "COMPLETED", "coverage": []}
    try:
        getattr(spec, profile)(ctx)
        ctx.remaining()
    except _DeadlineExceeded as exc:
        report.update(verdict="FAIL", termination_reason="CANDIDATE_DEADLINE_VIOLATION", error=str(exc))
    except (CandidateProgramError, AssertionError) as exc:
        if isinstance(exc, CandidateBuildError):
            kind = "BUILD_FAILED"
        elif isinstance(exc, CandidateStartupError):
            kind = "STARTUP_FAILED"
        else:
            kind = "BEHAVIOR_FAILED"
        report.update(verdict="FAIL", termination_reason="COUNTEREXAMPLE_FOUND", error_kind=kind, error=str(exc))
    except Exception as exc:
        report.update(verdict="INCONCLUSIVE", termination_reason="INFRA_ERROR",
                      error=f"{type(exc).__name__}: {exc}")
    finally:
        cleanup_errors = ctx.cleanup()
    if cleanup_errors:
        ctx.details["cleanup_errors"] = cleanup_errors
        if report["verdict"] == "PASS":
            report.update(verdict="INCONCLUSIVE", termination_reason="INFRA_ERROR",
                          error="failed to clean up candidate processes")

    report["details"] = {
        **ctx.details,
        "checkpoints": list(ctx.checkpoints),
    }
    if profile == "crash_recovery":
        passed = len(set(ctx.checkpoints) & set(spec.crash_scenarios))
        required = len(spec.crash_scenarios)
        report["coverage"] = [f"CRASH_RECOVERY({passed}/{required})"]
        if report["verdict"] == "PASS" and passed != required:
            report.update(verdict="INCONCLUSIVE", termination_reason="INFRA_ERROR",
                          error="crash profile omitted a required scenario checkpoint")
    elif report["verdict"] == "PASS":
        count = len(ctx.checkpoints)
        if not count:
            report.update(verdict="INCONCLUSIVE", termination_reason="INFRA_ERROR",
                          error=f"{profile} profile completed without a checkpoint")
            return report
        token = (
            f"CONCURRENT_SAMPLED({count},max_in_flight={spec.max_in_flight})"
            if profile == "concurrent"
            else f"SAMPLED({count})"
        )
        report["coverage"] = [token]

    return report


def _docker_main(*, language: str, profile: str, spec_name: str, budget: float) -> dict[str, Any]:
    from slb.program_services import get_program_service

    deadline = time.monotonic() + budget
    root = Path("/tmp/grading")
    root.mkdir(mode=0o700)
    candidate_dir = root / "candidate"
    workdir = root / "work"
    _copy_tree_safe(Path("/submission"), candidate_dir)
    workdir.mkdir()
    ctx = ProgramServiceContext(candidate_dir=candidate_dir, workdir=workdir,
                                language=language, deadline=deadline)
    return _evaluate_profile(get_program_service(spec_name), profile, ctx)


def grade_program_service_task(
    task_dir: Path,
    candidate_path: Path,
    *,
    profile: str = "functional",
    max_wall_seconds: float | None = None,
    sandbox: SandboxConfig | None = None,
) -> dict[str, Any]:
    """Grade one profile of a multi-file, multi-language `v2_cli_daemon` Track C task."""
    from slb.program_services import get_program_service
    from slb.snapshot import compute_submission_sha256, compute_task_content_sha256

    task = ProgramServiceTaskBundle.load(task_dir)
    if profile not in task.required_profiles:
        raise ValueError(f"unknown program service profile: {profile!r}")
    timeout = task.max_wall_seconds if max_wall_seconds is None else _wall_budget(max_wall_seconds)
    spec = get_program_service(task.program_service_spec)
    source = Path(candidate_path).absolute()
    candidate = source.resolve()
    docker = sandbox is not None and sandbox.mode == "docker"
    start = time.monotonic()

    report: dict[str, Any] = {
        "task_id": task.task_id,
        "track": task.track,
        "task_format": task.task_format,
        "language": task.language,
        "origin_date": task.origin_date,
        "family": task.family,
        "tier": task.tier,
        "quadrant": task.quadrant,
        "content_sha256": compute_task_content_sha256(task.task_dir),
        "profile": "sequential" if profile == "functional" else profile,
        "program_profile": profile,
        "verifier_revision": task.verifier_revision(profile),
        "coverage": [],
        "verdict": "PASS",
        "termination_reason": "COMPLETED",
        "official_eligible": False,
        "isolation_mode": sandbox.isolation_mode if docker else "trusted_local_subprocess",
    }
    if not candidate.exists():
        return dict(report, verdict="INVALID", score=0, error="candidate path does not exist",
                    wall_seconds=time.monotonic() - start)

    try:
        from slb.sandbox import SandboxError, resolve_docker_staging_root
        staging_root = resolve_docker_staging_root(sandbox) if docker else None
        with tempfile.TemporaryDirectory(prefix="slb-prog-", dir=staging_root) as tmp:
            tmp_p = Path(tmp).resolve()
            staged_candidate = tmp_p / "candidate"
            workdir = tmp_p / "work"
            try:
                if docker and source.is_symlink():
                    raise ValueError("Docker candidate must not be a symlink")
                if candidate.is_dir():
                    # Match runner archives, which bind the original workspace, not
                    # the subset copied for execution (e.g. no build caches).
                    report["submission_sha256"] = compute_submission_sha256(candidate)
                    _copy_tree_safe(candidate, staged_candidate)
                elif candidate.is_file():
                    staged_candidate.mkdir()
                    shutil.copy2(candidate, staged_candidate / candidate.name)
                    # Single files run under their original name inside a workspace.
                    report["submission_sha256"] = compute_submission_sha256(staged_candidate.resolve())
                else:
                    raise ValueError("candidate must be a regular file or directory")
            except (OSError, ValueError) as exc:
                return dict(report, verdict="INVALID", score=0, error=str(exc),
                            wall_seconds=time.monotonic() - start)
            if candidate.is_dir() and compute_submission_sha256(candidate) != report["submission_sha256"]:
                raise ValueError("Track C submission changed during staging")
            if docker:
                from slb.v2._docker_worker import run_docker_worker, worker_sources

                # Docker reads only the staged inputs. The build, verifier fixtures,
                # concurrent child groups and persisted crash state all live in tmpfs.
                report.update(run_docker_worker(
                    sandbox, staged_candidate, module=__name__,
                    sources=worker_sources("program_services", Path(__file__)),
                    kwargs={"language": task.language, "profile": profile,
                            "spec_name": task.program_service_spec,
                            "budget": max(0.0, start + timeout - time.monotonic())},
                    deadline=start + timeout, tmpfs_exec=task.language in {"go", "rust"},
                ))
                report["official_eligible"] = sandbox.is_official_isolation and timeout == task.max_wall_seconds
            else:
                workdir.mkdir()
                ctx = ProgramServiceContext(candidate_dir=staged_candidate, workdir=workdir,
                                            language=task.language, deadline=start + timeout)
                report.update(_evaluate_profile(spec, profile, ctx))
    except subprocess.TimeoutExpired:
        report.update(verdict="FAIL", termination_reason="CANDIDATE_DEADLINE_VIOLATION",
                      error=f"Candidate worker exceeded the {timeout:g}s wall-clock deadline")
    except (SandboxError, OSError, ValueError) as exc:
        report.update(verdict="INCONCLUSIVE", termination_reason="INFRA_ERROR",
                      error=f"{type(exc).__name__}: {exc}")
    if docker and report["termination_reason"] == "INFRA_ERROR":
        report["official_eligible"] = False

    report["score"] = int(report["verdict"] == "PASS")
    report["wall_seconds"] = time.monotonic() - start
    return report
