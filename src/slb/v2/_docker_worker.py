"""Internal Docker runner for isolated, stdlib-only grader workers.

The only host bind is the already-staged, read-only submission. Verifier code
and the report authentication key are delivered via stdin, not bind-mounted
or passed in argv/environment. The Linux worker makes itself non-dumpable
before loading either. Candidate subprocesses inherit neither that channel nor
its file descriptors; their writable state stays inside the container.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping

from slb.sandbox import (
    SandboxConfig,
    SandboxError,
    build_docker_client_env,
    build_docker_run_command,
    check_docker_available,
    cleanup_docker_container,
    generate_container_name,
)

_RESULT_LIMIT = 1024 * 1024


# Stdlib-only bootstrap. The loader keeps trusted sources out of the submission
# filesystem, even when a candidate and the grader run with the same UID.
_BOOTSTRAP = r"""
import ctypes, hashlib, hmac, importlib.abc, importlib.util, json, os, sys

# PR_SET_DUMPABLE=0 blocks same-UID process inspection, including /proc/PID/fd.
if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:
    raise OSError(ctypes.get_errno(), 'cannot protect Docker grader process')
stdin = sys.stdin
packet = json.load(stdin)
# Close the transport completely before running any untrusted subprocess.
stdin.close()
sys.stdin = sys.__stdin__ = open(os.devnull)
sources = packet['sources']

class MemoryLoader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def iter_modules(self, prefix=''):
        package = prefix.rstrip('.')
        if not package:
            return
        for name, (_, is_pkg) in sources.items():
            parent, _, child = name.rpartition('.')
            if parent == package:
                yield child, is_pkg

    def find_spec(self, fullname, path=None, target=None):
        if fullname in sources:
            return importlib.util.spec_from_loader(fullname, self, is_package=sources[fullname][1])
    def create_module(self, spec):
        return None
    def exec_module(self, module):
        name = module.__name__
        if sources[name][1]:
            module.__path__[:] = ['<slb-memory:' + name + '>']
        exec(compile(sources[name][0], '<slb verifier ' + name + '>', 'exec'), vars(module))

loader = MemoryLoader()
def import_path(path):
    if isinstance(path, str) and path.startswith('<slb-memory:'):
        package = path[len('<slb-memory:'):-1]
        class Paths:
            def iter_modules(self, prefix=''):
                for name, is_pkg in loader.iter_modules(package + '.'):
                    yield prefix + name, is_pkg
        return Paths()
    raise ImportError
sys.path_hooks.insert(0, import_path)
sys.meta_path.insert(0, loader)
module = __import__(packet['module'], fromlist=['_docker_main'])
result = module._docker_main(**packet['kwargs'])
body = json.dumps(result, ensure_ascii=True, allow_nan=False).encode('ascii')
if len(body) > 1048576:
    raise ValueError('Docker grader report exceeds size limit')
mac = hmac.digest(bytes.fromhex(packet['secret']), body, hashlib.sha256).hex().encode('ascii')
sys.stdout.buffer.write(mac + b'\n' + body)
sys.stdout.buffer.flush()
"""


def worker_sources(package: str, entry: Path) -> dict[str, tuple[str, bool]]:
    """Collect only the stdlib grader entry and the named verifier package."""
    root = Path(__file__).resolve().parents[1]
    pkg_root = root / package
    sources = {
        "slb": ("", True),
        "slb._plugin_loader": ((root / "_plugin_loader.py").read_text(encoding="utf-8"), False),
        "slb.v2": ("", True),
        f"slb.v2.{entry.stem}": (entry.read_text(encoding="utf-8"), False),
        # The sandbox API is host-only. Workers import its names for annotations,
        # but use ordinary POSIX subprocesses inside Docker, never Docker-in-Docker.
        "slb.sandbox": ("", False),
        "slb.v2._docker_worker": ("", False),
    }
    for path in pkg_root.glob("*.py"):
        if path.name == "__init__.py":
            name = f"slb.{package}"
        else:
            name = f"slb.{package}.{path.stem}"
        sources[name] = (path.read_text(encoding="utf-8"), path.name == "__init__.py")
    from slb._plugin_loader import discover_private_plugin_files

    extra_files = discover_private_plugin_files(package)
    if extra_files:
        priv_pkg = f"slb._priv_{package}"
        sources[priv_pkg] = ("", True)
        for stem, path in extra_files:
            sources[f"{priv_pkg}.{stem}"] = (path.read_text(encoding="utf-8"), False)
    return sources


def run_docker_worker(
    sandbox: SandboxConfig,
    staged: Path,
    *,
    module: str,
    sources: Mapping[str, tuple[str, bool]],
    kwargs: dict[str, Any],
    deadline: float,
    tmpfs_exec: bool,
) -> dict[str, Any]:
    """Run a grading worker with a hard wall deadline and authenticate its result."""
    if not sandbox.is_official_isolation:
        raise SandboxError("Docker grading requires non-root, network-none, read-only hardened isolation")
    available, detail = check_docker_available(sandbox, timeout_seconds=min(5.0, max(0.1, deadline - time.monotonic())))
    if not available:
        raise SandboxError(detail)
    name = generate_container_name("slb-worker")
    secret = secrets.token_bytes(32)
    packet = json.dumps({"module": module, "sources": sources, "kwargs": kwargs, "secret": secret.hex()}).encode()
    argv = build_docker_run_command(
        sandbox, ("python3", "-I", "-B", "-S", "-c", _BOOTSTRAP),
        mounts=((staged, "/submission", True),), workdir="/tmp", interactive_stdio=True,
        container_name=name, tmpfs_exec=tmpfs_exec,
        env={"HOME": "/tmp", "TMPDIR": "/tmp", "GOCACHE": "/tmp/go-cache", "GOPATH": "/tmp/go",
             "GOTOOLCHAIN": "local", "GOPROXY": "off", "GOSUMDB": "off", "CARGO_NET_OFFLINE": "true",
             "CARGO_HOME": "/tmp/cargo-home"},
    )
    # A separate same-UID tini would inherit the transport FDs. Run the
    # protected worker as PID 1 instead. Docker must not log the report stream.
    argv = (*argv[:2], "--init=false", "--log-driver=none", *(arg for arg in argv[2:] if arg != "--init"))
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        with subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
            env=build_docker_client_env(), start_new_session=True,
        ) as proc:
            try:
                proc.communicate(input=packet, timeout=max(0.0, deadline - time.monotonic()))
            except BaseException:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                proc.wait()
                cleanup_docker_container(sandbox, name)
                raise
        if proc.returncode != 0:
            stderr.seek(max(0, stderr.tell() - 2000))
            detail = stderr.read(2000).decode("utf-8", errors="replace").strip()
            raise SandboxError(f"Docker grader exited with status {proc.returncode}: {detail}")
        stdout.seek(0)
        digest, sep, body = stdout.read(_RESULT_LIMIT + 66).partition(b"\n")
    if not sep or len(body) > _RESULT_LIMIT or not hmac.compare_digest(
        digest, hmac.digest(secret, body, hashlib.sha256).hex().encode("ascii")
    ):
        raise SandboxError("Docker grader did not produce an authenticated report")
    data = json.loads(body)
    if not isinstance(data, dict):
        raise SandboxError("Docker grader report is not an object")
    return data
