"""Containerized & Local Isolation Sandbox Abstraction for StateLogic-Bench.

Implements Proposal v1.0 §6.1 & Spec 04 §4 isolation guarantees:
- Strictly distinguishes `trusted_local_subprocess` (`official_eligible=False`) from hardened
  network-isolated container execution (`official_isolated_docker`, `official_eligible=True`).
- NEVER silently falls back from `docker` mode to `local` execution.
- Validates image names, bind mount paths (rejecting symlinks, relative traversal, CSV/NUL
  injection), environment variable names, and container hardening flags.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

_VALID_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VALID_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,255}$")
_VALID_USER_RE = re.compile(r"^[A-Za-z0-9._-]+(:[A-Za-z0-9._-]+)?$")
_VALID_CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_POSITIVE_NUMERIC_UID_RE = re.compile(r"^[1-9][0-9]*(:[1-9][0-9]*)?$")

# Minimal safe host environment variables needed by the host `docker` CLI client
# (e.g. Colima/OrbStack contexts in $HOME/.docker, custom DOCKER_HOST, rootless XDG_RUNTIME_DIR).
# NOTE: Containerized candidate processes NEVER inherit this env; they only see explicit `-e` flags.
_DOCKER_CLIENT_ENV_KEYS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "HOME",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "XDG_RUNTIME_DIR",
)


def build_docker_client_env() -> Dict[str, str]:
    """Build a minimal host environment for invoking the `docker` CLI without breaking contexts/sockets."""
    env: Dict[str, str] = {}
    for k in _DOCKER_CLIENT_ENV_KEYS:
        if k in os.environ:
            env[k] = os.environ[k]
    return env


def is_managed_docker_run_command(cmd: Sequence[str]) -> bool:
    """Return True iff `cmd` is an SLB-managed `docker run ... --label slb.managed=true ...` argv."""
    return len(cmd) >= 4 and str(cmd[1]) == "run" and "slb.managed=true" in cmd


class SandboxError(Exception):
    """Base error for sandbox configuration or validation failures."""


class SandboxUnavailableError(SandboxError):
    """Raised when the requested isolation backend (e.g. Docker daemon) is unavailable."""


@dataclass(frozen=True)
class SandboxConfig:
    """Declarative isolation configuration for executable submissions."""

    mode: str = "local"  # "local" | "docker"
    image: str = "slb-multilang:2027"
    memory_mb: int = 1536
    cpus: float = 1.0
    pids_limit: int = 256
    network_none: bool = True
    read_only_root: bool = True
    tmpfs_mb: int = 768
    drop_all_caps: bool = True
    no_new_privileges: bool = True
    user: str = "65534:65534"
    docker_bin: str = "docker"
    staging_dir: Optional[str] = None

    def __post_init__(self) -> None:
        if self.mode not in ("local", "docker"):
            raise SandboxError(f"Unsupported sandbox mode {self.mode!r}; expected 'local' or 'docker'")
        if not isinstance(self.image, str) or not _VALID_IMAGE_RE.match(self.image):
            raise SandboxError(f"Invalid container image reference: {self.image!r}")
        if not isinstance(self.memory_mb, int) or isinstance(self.memory_mb, bool) or self.memory_mb < 64:
            raise SandboxError(f"memory_mb must be an integer >= 64, got {self.memory_mb!r}")
        if (
            not isinstance(self.cpus, (int, float))
            or isinstance(self.cpus, bool)
            or not math.isfinite(float(self.cpus))
            or float(self.cpus) <= 0.0
        ):
            raise SandboxError(f"cpus must be a finite number > 0, got {self.cpus!r}")
        if not isinstance(self.pids_limit, int) or isinstance(self.pids_limit, bool) or self.pids_limit < 16:
            raise SandboxError(f"pids_limit must be an integer >= 16, got {self.pids_limit!r}")
        if not isinstance(self.tmpfs_mb, int) or isinstance(self.tmpfs_mb, bool) or self.tmpfs_mb < 16:
            raise SandboxError(f"tmpfs_mb must be an integer >= 16, got {self.tmpfs_mb!r}")
        if not isinstance(self.user, str) or not _VALID_USER_RE.match(self.user):
            raise SandboxError(f"Invalid container user spec: {self.user!r}")
        if not isinstance(self.docker_bin, str) or not self.docker_bin.strip() or "\x00" in self.docker_bin:
            raise SandboxError(f"Invalid docker binary path: {self.docker_bin!r}")
        if self.staging_dir is not None:
            if (
                not isinstance(self.staging_dir, str)
                or not self.staging_dir.strip()
                or any(ch in self.staging_dir for ch in (",", "\n", "\r", "\x00"))
            ):
                raise SandboxError(f"Invalid staging_dir path: {self.staging_dir!r}")

    @property
    def is_non_root_user(self) -> bool:
        """Require explicit positive numeric UID (and optional positive numeric GID) for official isolation."""
        return bool(_POSITIVE_NUMERIC_UID_RE.match(self.user))

    @property
    def is_official_isolation(self) -> bool:
        """True ONLY for strictly hardened network-isolated Docker containers."""
        return (
            self.mode == "docker"
            and self.network_none
            and self.read_only_root
            and self.drop_all_caps
            and self.no_new_privileges
            and self.is_non_root_user
            and self.memory_mb >= 64
            and self.pids_limit >= 16
        )

    @property
    def isolation_mode(self) -> str:
        if self.mode == "local":
            return "trusted_local_subprocess"
        if self.is_official_isolation:
            return "official_isolated_docker"
        return "docker_unhardened"

    def to_dict(self) -> Dict[str, object]:
        return {
            "mode": self.mode,
            "isolation_mode": self.isolation_mode,
            "official_isolation": self.is_official_isolation,
            "image": self.image if self.mode == "docker" else None,
            "network_none": self.network_none if self.mode == "docker" else False,
            "read_only_root": self.read_only_root if self.mode == "docker" else False,
            "drop_all_caps": self.drop_all_caps if self.mode == "docker" else False,
            "no_new_privileges": self.no_new_privileges if self.mode == "docker" else False,
            "user": self.user if self.mode == "docker" else None,
            "memory_mb": self.memory_mb if self.mode == "docker" else None,
            "tmpfs_mb": self.tmpfs_mb if self.mode == "docker" else None,
            "cpus": float(self.cpus) if self.mode == "docker" else None,
            "pids_limit": self.pids_limit if self.mode == "docker" else None,
        }


def generate_container_name(prefix: str = "slb") -> str:
    """Generate a unique, valid Docker container name for reliable daemon-side cleanup."""
    safe_prefix = re.sub(r"[^A-Za-z0-9_.-]+", "-", prefix).strip("-.") or "slb"
    return f"{safe_prefix[:32]}-{uuid.uuid4().hex[:16]}"


def resolve_docker_staging_root(cfg: SandboxConfig) -> Optional[Path]:
    """Return a host directory suitable for Docker bind-mounted temporary staging, or None for system temp.

    On macOS (`darwin`), Docker VMs (Colima / Lima / Rancher Desktop) share `$HOME` by default but often
    do NOT share `/private/var/folders/...` (the default macOS `TMPDIR`). Using `$HOME/.cache/slb-docker-staging`
    (or explicit `cfg.staging_dir` / `SLB_DOCKER_STAGING_DIR`) ensures bind mounts work out of the box
    while preserving native `/tmp` staging on Linux.
    """
    if cfg.mode != "docker":
        return None
    explicit = cfg.staging_dir or os.environ.get("SLB_DOCKER_STAGING_DIR")
    if explicit:
        raw_p = Path(explicit).expanduser()
        if raw_p.is_symlink():
            raise SandboxError(f"Refusing symlinked Docker staging_dir: {raw_p}")
        resolved = raw_p.resolve()
        if any(ch in str(resolved) for ch in (",", "\n", "\r", "\x00")):
            raise SandboxError(f"Docker staging_dir contains unsafe delimiter characters: {resolved}")
        resolved.mkdir(parents=True, exist_ok=True)
        return resolved
    if sys.platform == "darwin":
        try:
            cand = Path.home() / ".cache" / "slb-docker-staging"
            if cand.is_symlink():
                return None
            cand.mkdir(parents=True, exist_ok=True)
            resolved = cand.resolve()
            if any(ch in str(resolved) for ch in (",", "\n", "\r", "\x00")):
                return None
            # Quick writability probe so read-only $HOME environments fall back cleanly
            probe = Path(tempfile.mkdtemp(prefix=".probe_", dir=str(resolved)))
            probe.rmdir()
            return resolved
        except OSError:
            return None
    return None


def cleanup_docker_container(cfg: SandboxConfig, container_name: str, *, timeout_seconds: float = 5.0) -> bool:
    """Force-remove a managed container on the Docker daemon to prevent post-timeout orphans."""
    if cfg.mode != "docker" or not _VALID_CONTAINER_NAME_RE.match(container_name):
        return False
    return cleanup_docker_container_by_bin(cfg.docker_bin, container_name, timeout_seconds=timeout_seconds)


def cleanup_docker_container_by_bin(
    docker_bin: str,
    container_name: str,
    *,
    timeout_seconds: float = 5.0,
) -> bool:
    """Force-remove a managed container using explicit `docker_bin` and minimal Docker client env."""
    if not docker_bin or not _VALID_CONTAINER_NAME_RE.match(container_name):
        return False
    try:
        res = subprocess.run(
            [docker_bin, "rm", "-f", container_name],
            capture_output=True,
            text=True,
            env=build_docker_client_env(),
            timeout=timeout_seconds,
        )
        return res.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def check_docker_available(cfg: SandboxConfig, *, timeout_seconds: float = 5.0) -> Tuple[bool, str]:
    """Probe Docker daemon connectivity without falling back to local execution."""
    if cfg.mode != "docker":
        return False, f"Sandbox mode is {cfg.mode!r}, not 'docker'"
    try:
        res = subprocess.run(
            [cfg.docker_bin, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            env=build_docker_client_env(),
            timeout=timeout_seconds,
        )
    except OSError as exc:
        return False, f"Docker binary {cfg.docker_bin!r} could not be executed: {exc}"
    except subprocess.TimeoutExpired:
        return False, f"Docker daemon probe timed out after {timeout_seconds}s"
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip() or f"exit code {res.returncode}"
        return False, f"Docker daemon unavailable: {detail}"
    version = res.stdout.strip() or "unknown"
    return True, version


def _validate_bind_mount(host_path: Path, container_path: str, read_only: bool) -> str:
    if host_path.is_symlink():
        raise SandboxError(f"Refusing to bind-mount symlinked host path: {host_path}")
    resolved = host_path.resolve()
    if not resolved.exists():
        raise SandboxError(f"Bind-mount host path does not exist: {resolved}")
    src_str = str(resolved)
    if any(ch in src_str for ch in (",", "\n", "\r", "\x00")):
        raise SandboxError(f"Host mount path contains unsafe delimiter characters: {src_str!r}")
    if (
        not isinstance(container_path, str)
        or not container_path.startswith("/")
        or ".." in container_path.split("/")
        or any(ch in container_path for ch in (",", ":", "\n", "\r", "\x00"))
    ):
        raise SandboxError(f"Invalid container mount destination: {container_path!r}")
    spec = f"type=bind,src={src_str},dst={container_path}"
    if read_only:
        spec += ",readonly"
    return spec


def build_docker_run_command(
    cfg: SandboxConfig,
    inner_cmd: Sequence[str],
    *,
    mounts: Sequence[Tuple[Path, str, bool]] = (),
    workdir: str = "/workspace",
    env: Optional[Mapping[str, str]] = None,
    interactive_stdio: bool = False,
    tmpfs_exec: bool = False,
    container_name: Optional[str] = None,
) -> Tuple[str, ...]:
    """Construct a hardened, argument-injection-safe `docker run` argv tuple."""
    if cfg.mode != "docker":
        raise SandboxError(f"build_docker_run_command requires mode='docker', got {cfg.mode!r}")
    if (
        not inner_cmd
        or not isinstance(inner_cmd[0], str)
        or not inner_cmd[0]
        or any(not isinstance(a, str) or "\x00" in a for a in inner_cmd)
    ):
        raise SandboxError("inner_cmd must start with a non-empty executable and contain NUL-free strings")
    if not workdir.startswith("/") or ".." in workdir.split("/") or "\x00" in workdir:
        raise SandboxError(f"Invalid container workdir: {workdir!r}")

    argv: List[str] = [cfg.docker_bin, "run", "--rm", "--init", "--pull=never", "--label", "slb.managed=true"]
    if container_name is not None:
        if not _VALID_CONTAINER_NAME_RE.match(container_name):
            raise SandboxError(f"Invalid Docker container name: {container_name!r}")
        argv.extend(["--name", container_name])
    if interactive_stdio:
        argv.append("-i")
    if cfg.network_none:
        argv.append("--network=none")
    if cfg.read_only_root:
        argv.append("--read-only")
    # Native compiler/linker outputs need to execute from writable storage. The
    # opt-in only changes the per-container tmpfs, not the rootfs or host mounts.
    exec_flag = "exec" if tmpfs_exec else "noexec"
    argv.extend(["--tmpfs", f"/tmp:rw,{exec_flag},nosuid,nodev,size={cfg.tmpfs_mb}m"])
    if cfg.drop_all_caps:
        argv.append("--cap-drop=ALL")
    if cfg.no_new_privileges:
        argv.append("--security-opt=no-new-privileges:true")
    argv.extend(
        [
            f"--memory={cfg.memory_mb}m",
            f"--memory-swap={cfg.memory_mb}m",
            f"--cpus={cfg.cpus}",
            f"--pids-limit={cfg.pids_limit}",
            "--user",
            cfg.user,
            "--workdir",
            workdir,
        ]
    )

    for host_p, dst_p, ro in mounts:
        argv.extend(["--mount", _validate_bind_mount(host_p, dst_p, ro)])

    if env:
        for k, v in sorted(env.items()):
            if not _VALID_ENV_KEY_RE.match(k):
                raise SandboxError(f"Invalid container environment variable name: {k!r}")
            if not isinstance(v, str) or "\x00" in v:
                raise SandboxError(f"Invalid container environment variable value for {k!r}")
            argv.extend(["-e", f"{k}={v}"])

    argv.append(cfg.image)
    argv.extend(inner_cmd)
    return tuple(argv)


def wrap_track_c_candidate_in_docker(
    candidate_path: Optional[Path],
    cfg: SandboxConfig,
    *,
    profile: str,
    container_name: Optional[str] = None,
    has_host_env: bool = False,
) -> Tuple[str, ...]:
    """Wrap a single Track C candidate artifact in a hardened read-only networkless container.

    Mounts ONLY the single candidate file (never its parent directory) read-only at `/candidate/<name>`.
    """
    if profile == "crash_recovery" or has_host_env:
        raise SandboxError(
            "Docker sandbox for Track C crash_recovery or host_env isolation probes requires a Unix-socket "
            "host-env sidecar (refusing to enable --network=host or weaken --network=none isolation)"
        )
    if candidate_path is None:
        raise SandboxError(
            "Docker sandbox for Track C requires an explicit single-file candidate_path "
            "(arbitrary host candidate_command cannot be safely bind-mounted)"
        )
    if candidate_path.is_symlink():
        raise SandboxError(f"Refusing to mount symlinked Track C candidate: {candidate_path}")
    resolved = candidate_path.resolve()
    if not resolved.is_file():
        raise SandboxError(f"Track C candidate file not found: {resolved}")

    fname = resolved.name
    if not re.match(r"^[A-Za-z0-9._-]+$", fname):
        raise SandboxError(f"Unsafe Track C candidate filename for container mount: {fname!r}")
    dst = f"/candidate/{fname}"
    suffix = resolved.suffix.lower()
    if suffix == ".py":
        inner = ("python3", "-u", dst)
    elif suffix in (".mjs", ".js"):
        inner = ("node", dst)
    else:
        inner = (dst,)

    return build_docker_run_command(
        cfg,
        inner,
        mounts=((resolved, dst, True),),
        workdir="/tmp",
        env={"PYTHONDONTWRITEBYTECODE": "1", "HOME": "/tmp", "TMPDIR": "/tmp"},
        interactive_stdio=True,
        container_name=container_name,
    )


def wrap_a2_test_command_in_docker(
    ws_dir: Path,
    junit_dir: Optional[Path],
    container_test_cmd: Sequence[str],
    cfg: SandboxConfig,
    *,
    tmpfs_exec: bool = False,
    container_name: Optional[str] = None,
) -> Tuple[str, ...]:
    """Wrap a Track A2 test command in a hardened read-only container.

    Mounts the materialized workspace (with `.git` stripped) read-only at `/workspace`,
    and optionally mounts an isolated host directory at `/slb_junit` for JUnit XML output.
    """
    mounts: List[Tuple[Path, str, bool]] = [(ws_dir, "/workspace", True)]
    if junit_dir is not None:
        mounts.append((junit_dir, "/slb_junit", False))
    container_pypath = "/workspace/src:/workspace" if (ws_dir / "src").is_dir() else "/workspace"
    return build_docker_run_command(
        cfg,
        container_test_cmd,
        mounts=mounts,
        workdir="/workspace",
        env={
            "PYTHONPATH": container_pypath,
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": "/tmp",
            "TMPDIR": "/tmp",
            "GOCACHE": "/tmp/go-cache",
            "GOPATH": "/tmp/go",
            "GOTOOLCHAIN": "local",
            "GOPROXY": "off",
            "GOSUMDB": "off",
            "CARGO_HOME": "/tmp/cargo-home",
            "CARGO_NET_OFFLINE": "true",
            "CARGO_TARGET_DIR": "/tmp/cargo-target",
        },
        tmpfs_exec=tmpfs_exec,
        container_name=container_name,
    )


_ALLOWED_CONTESTANT_NETWORKS = frozenset({"bridge", "none"})
_RESERVED_CONTESTANT_DST_PREFIXES = ("/workspace", "/tmp", "/etc", "/proc", "/sys", "/dev")


@dataclass(frozen=True)
class ContestantSandboxConfig:
    """Hardened container isolation configuration for executing a contestant harness.

    Separates contestant execution from the grader host filesystem:
    - The contestant container NEVER sees host `tasks_dir`, private anchors, or grader code.
    - Only the current task's leak-free export dir and per-item output/usage dirs are mounted.
    - Network defaults to `bridge` so the agent can call external LLM APIs (never `--network=host`),
      while grading remains strictly `--network=none` inside `SandboxConfig`.
    """

    mode: str = "local"  # "local" | "docker"
    image: str = "slb-contestant:2027"
    network_mode: str = "bridge"  # "bridge" | "none"
    memory_mb: int = 4096
    cpus: float = 2.0
    pids_limit: int = 512
    read_only_root: bool = True
    tmpfs_mb: int = 1024
    drop_all_caps: bool = True
    no_new_privileges: bool = True
    user: str = "65534:65534"
    docker_bin: str = "docker"
    staging_dir: Optional[str] = None
    env_passthrough: Tuple[str, ...] = ()
    extra_ro_mounts: Tuple[Tuple[Path, str], ...] = ()

    def __post_init__(self) -> None:
        if self.mode not in ("local", "docker"):
            raise SandboxError(f"Unsupported contestant sandbox mode {self.mode!r}; expected 'local' or 'docker'")
        if not isinstance(self.image, str) or not _VALID_IMAGE_RE.match(self.image):
            raise SandboxError(f"Invalid contestant container image reference: {self.image!r}")
        if self.network_mode not in _ALLOWED_CONTESTANT_NETWORKS:
            raise SandboxError(
                f"Unsupported contestant network_mode {self.network_mode!r}; "
                f"expected one of {sorted(_ALLOWED_CONTESTANT_NETWORKS)} (never 'host')"
            )
        if not isinstance(self.memory_mb, int) or isinstance(self.memory_mb, bool) or self.memory_mb < 128:
            raise SandboxError(f"memory_mb must be an integer >= 128, got {self.memory_mb!r}")
        if (
            not isinstance(self.cpus, (int, float))
            or isinstance(self.cpus, bool)
            or not math.isfinite(float(self.cpus))
            or float(self.cpus) <= 0.0
        ):
            raise SandboxError(f"cpus must be a finite number > 0, got {self.cpus!r}")
        if not isinstance(self.pids_limit, int) or isinstance(self.pids_limit, bool) or self.pids_limit < 32:
            raise SandboxError(f"pids_limit must be an integer >= 32, got {self.pids_limit!r}")
        if not isinstance(self.tmpfs_mb, int) or isinstance(self.tmpfs_mb, bool) or self.tmpfs_mb < 64:
            raise SandboxError(f"tmpfs_mb must be an integer >= 64, got {self.tmpfs_mb!r}")
        if not isinstance(self.user, str) or not _VALID_USER_RE.match(self.user):
            raise SandboxError(f"Invalid contestant container user spec: {self.user!r}")
        if not isinstance(self.docker_bin, str) or not self.docker_bin.strip() or "\x00" in self.docker_bin:
            raise SandboxError(f"Invalid docker binary path: {self.docker_bin!r}")
        if self.staging_dir is not None:
            if (
                not isinstance(self.staging_dir, str)
                or not self.staging_dir.strip()
                or any(ch in self.staging_dir for ch in (",", "\n", "\r", "\x00"))
            ):
                raise SandboxError(f"Invalid staging_dir path: {self.staging_dir!r}")
        for key in self.env_passthrough:
            if not isinstance(key, str) or not _VALID_ENV_KEY_RE.match(key):
                raise SandboxError(f"Invalid contestant env passthrough key: {key!r}")
        for host_p, dst_p in self.extra_ro_mounts:
            if not isinstance(dst_p, str) or not dst_p.startswith("/") or ".." in dst_p.split("/"):
                raise SandboxError(f"Invalid contestant mount destination: {dst_p!r}")
            norm_dst = dst_p.rstrip("/") or "/"
            if norm_dst == "/" or any(
                norm_dst == pref or norm_dst.startswith(pref + "/") for pref in _RESERVED_CONTESTANT_DST_PREFIXES
            ):
                raise SandboxError(f"Contestant extra mount destination {dst_p!r} overlaps a reserved container path")

    @property
    def is_non_root_user(self) -> bool:
        return bool(_POSITIVE_NUMERIC_UID_RE.match(self.user))

    @property
    def is_official_contestant_isolation(self) -> bool:
        return (
            self.mode == "docker"
            and self.network_mode in _ALLOWED_CONTESTANT_NETWORKS
            and self.read_only_root
            and self.drop_all_caps
            and self.no_new_privileges
            and self.is_non_root_user
            and self.memory_mb >= 128
            and self.pids_limit >= 32
        )

    @property
    def isolation_mode(self) -> str:
        if self.mode == "local":
            return "local_host_runner"
        if self.is_official_contestant_isolation:
            return "official_isolated_docker"
        return "docker_unhardened"

    def to_dict(self) -> Dict[str, object]:
        return {
            "mode": self.mode,
            "isolation_mode": self.isolation_mode,
            "official_isolation": self.is_official_contestant_isolation,
            "image": self.image if self.mode == "docker" else None,
            "network_mode": self.network_mode if self.mode == "docker" else None,
            "read_only_root": self.read_only_root if self.mode == "docker" else False,
            "drop_all_caps": self.drop_all_caps if self.mode == "docker" else False,
            "no_new_privileges": self.no_new_privileges if self.mode == "docker" else False,
            "user": self.user if self.mode == "docker" else None,
            "memory_mb": self.memory_mb if self.mode == "docker" else None,
            "tmpfs_mb": self.tmpfs_mb if self.mode == "docker" else None,
            "cpus": float(self.cpus) if self.mode == "docker" else None,
            "pids_limit": self.pids_limit if self.mode == "docker" else None,
            "env_passthrough_keys": list(self.env_passthrough) if self.mode == "docker" else [],
            "extra_ro_mounts": [[str(p), d] for p, d in self.extra_ro_mounts] if self.mode == "docker" else [],
        }


def build_contestant_docker_run_command(
    cfg: ContestantSandboxConfig,
    inner_cmd: Sequence[str],
    *,
    export_dir: Path,
    out_dir: Path,
    usage_dir: Path,
    env: Optional[Mapping[str, str]] = None,
    container_name: Optional[str] = None,
) -> Tuple[Tuple[str, ...], Dict[str, str]]:
    """Build hardened `docker run` argv + minimal client env for a contestant harness container.

    Secrets in `cfg.env_passthrough` are passed via `-e KEY` (never `-e KEY=VAL` in argv)
    so credentials never leak into `ps` or runner logs.
    """
    if cfg.mode != "docker":
        raise SandboxError(f"build_contestant_docker_run_command requires mode='docker', got {cfg.mode!r}")
    if (
        not inner_cmd
        or not isinstance(inner_cmd[0], str)
        or not inner_cmd[0]
        or any(not isinstance(a, str) or "\x00" in a for a in inner_cmd)
    ):
        raise SandboxError("inner_cmd must start with a non-empty executable and contain NUL-free strings")

    argv: List[str] = [cfg.docker_bin, "run", "--rm", "--init", "--pull=never", "--label", "slb.managed=true"]
    if container_name is not None:
        if not _VALID_CONTAINER_NAME_RE.match(container_name):
            raise SandboxError(f"Invalid Docker container name: {container_name!r}")
        argv.extend(["--name", container_name])
    argv.append(f"--network={cfg.network_mode}")
    if cfg.read_only_root:
        argv.append("--read-only")
    argv.extend(["--tmpfs", f"/tmp:rw,exec,nosuid,nodev,size={cfg.tmpfs_mb}m"])
    if cfg.drop_all_caps:
        argv.append("--cap-drop=ALL")
    if cfg.no_new_privileges:
        argv.append("--security-opt=no-new-privileges:true")
    argv.extend(
        [
            f"--memory={cfg.memory_mb}m",
            f"--memory-swap={cfg.memory_mb}m",
            f"--cpus={cfg.cpus}",
            f"--pids-limit={cfg.pids_limit}",
            "--user",
            cfg.user,
            "--workdir",
            "/workspace/export",
        ]
    )

    mounts: List[Tuple[Path, str, bool]] = [
        (export_dir, "/workspace/export", False),
        (out_dir, "/workspace/out", False),
        (usage_dir, "/workspace/usage", False),
    ]
    for host_p, dst_p in cfg.extra_ro_mounts:
        mounts.append((Path(host_p), dst_p, True))
    for host_p, dst_p, ro in mounts:
        argv.extend(["--mount", _validate_bind_mount(host_p, dst_p, ro)])

    fixed_env: Dict[str, str] = {"HOME": "/tmp", "TMPDIR": "/tmp"}
    if env:
        fixed_env.update(env)
    for k, v in sorted(fixed_env.items()):
        if not _VALID_ENV_KEY_RE.match(k):
            raise SandboxError(f"Invalid container environment variable name: {k!r}")
        if not isinstance(v, str) or "\x00" in v:
            raise SandboxError(f"Invalid container environment variable value for {k!r}")
        argv.extend(["-e", f"{k}={v}"])

    client_env = build_docker_client_env()
    for key in sorted(set(cfg.env_passthrough)):
        if key in fixed_env:
            continue
        if key in os.environ:
            argv.extend(["-e", key])
            client_env[key] = os.environ[key]

    argv.append(cfg.image)
    argv.extend(inner_cmd)
    return tuple(argv), client_env
