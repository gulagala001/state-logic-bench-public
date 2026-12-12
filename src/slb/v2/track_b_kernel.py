"""Export and grade v2 Track B design kernels.

Local grading is only process isolation; run only trusted code locally. The
Docker worker runs the oracle and the candidate in separate Linux processes
and exchanges NDJSON over private pipes, without staging the oracle on disk.
"""

from __future__ import annotations

import hashlib
import importlib.util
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
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from slb.design_kernels import InvalidCandidate, get_design_kernel

if TYPE_CHECKING:
    from slb.sandbox import SandboxConfig


_DEFAULT_SEED = 20261124
_GATE_NAMES = (
    "gate1_safety",
    "gate2_usability",
    "gate3_self_healing",
    "gate4_fuzz_interleaving",
)
_RESULT_LIMIT = 1024 * 1024
_PUBLIC_FILES = {
    "prompt.md": "prompt.md",
    "contract.py": "contract.py",
    "solution.py": "solution_starter.py",
}
_LANGUAGE_PUBLIC_FILES: dict[str, dict[str, str]] = {
    "python": _PUBLIC_FILES,
    "typescript": {
        "prompt.md": "prompt.md",
        "contract.ts": "contract.ts",
        "solution.ts": "solution_starter.ts",
    },
    "go": {
        "prompt.md": "prompt.md",
        "go.mod": "go.mod",
        "contract.go": "contract.go",
        "solution.go": "solution_starter.go",
    },
    "rust": {
        "prompt.md": "prompt.md",
        "Cargo.toml": "Cargo.toml",
        "src/contract.rs": "src/contract.rs",
        "src/lib.rs": "src/lib_starter.rs",
    },
}
_LANGUAGE_SOLUTION_FILE: dict[str, str] = {
    "python": "solution.py",
    "typescript": "solution.ts",
    "go": "solution.go",
    "rust": "src/lib.rs",
}
_LANGUAGE_CONTRACT_FILES: dict[str, tuple[str, ...]] = {
    "python": ("contract.py",),
    "typescript": ("contract.ts",),
    "go": ("go.mod", "contract.go"),
    "rust": ("Cargo.toml", "src/contract.rs"),
}
_LANGUAGE_HARNESS_FILES: dict[str, tuple[str, ...]] = {
    "python": ("harness.py",),
    "typescript": ("harness.ts",),
    "go": ("harness_main.go",),
    "rust": ("src/bin/slb_harness.rs",),
}


@dataclass(frozen=True)
class DesignKernelTaskBundle:
    task_format: str
    track: str
    task_id: str
    origin_date: str
    family: str
    tier: int
    quadrant: str
    design_kernel_spec: str
    max_wall_seconds: float
    private_anchor: bool = False
    language: str = "python"

    def verifier_revision(self) -> int:
        return getattr(get_design_kernel(self.design_kernel_spec), "verifier_revision", 1)


def _positive_wall_seconds(value: Any) -> float:
    if type(value) in (int, float):
        try:
            seconds = float(value)
        except OverflowError:
            pass
        else:
            if math.isfinite(seconds) and seconds > 0:
                return seconds
    raise ValueError("max_wall_seconds must be a finite positive number")


def load_design_kernel_task(task_dir: Path) -> DesignKernelTaskBundle:
    """Load exactly the v2 design-kernel metadata schema from task.json."""
    # The worker is stdlib-only and never needs legacy IR or scoring machinery.
    from slb.core import IRValidationError, parse_json_str
    from slb.scoring import parse_strict_iso_date

    meta_path = Path(task_dir) / "task.json"
    try:
        data = parse_json_str(meta_path.read_text(encoding="utf-8"))
    except IRValidationError as exc:
        raise ValueError(f"Invalid design kernel metadata in {meta_path}: {exc}") from exc
    expected = {field.name for field in fields(DesignKernelTaskBundle)}
    missing = expected - data.keys() - {"private_anchor", "language"}
    extra = data.keys() - expected
    if missing or extra:
        raise ValueError(f"Invalid task.json fields: missing={sorted(missing)}, extra={sorted(extra)}")
    if data["task_format"] != "v2_design_kernel" or data["track"] != "B":
        raise ValueError("Expected task_format='v2_design_kernel' and track='B'")
    language = data.get("language", "python")
    if not isinstance(language, str) or language not in _LANGUAGE_PUBLIC_FILES:
        raise ValueError(f"Unsupported language {language!r}; expected one of {sorted(_LANGUAGE_PUBLIC_FILES)}")
    data["language"] = language
    for key in ("task_id", "family", "quadrant", "design_kernel_spec"):
        value = data[key]
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError(f"{key} must be a non-empty canonical string")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", data["task_id"]):
        raise ValueError(f"Invalid task_id: {data['task_id']!r}")
    parse_strict_iso_date(data["origin_date"], "task.json origin_date")
    if type(data["tier"]) is not int or not 1 <= data["tier"] <= 3:
        raise ValueError("tier must be an integer in 1..3")
    if type(data.get("private_anchor", False)) is not bool:
        raise ValueError("private_anchor must be a boolean")
    data["max_wall_seconds"] = _positive_wall_seconds(data["max_wall_seconds"])
    return DesignKernelTaskBundle(**data)


def _copy_public(source: Path, destination: Path) -> None:
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"Expected a regular, non-symlinked public file: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def export_design_kernel_task(task_dir: Path, out_dir: Path, *, allow_private_anchor: bool = False) -> dict:
    """Publish only the allow-listed contestant files in a clean directory."""
    task_dir = Path(task_dir).resolve()
    bundle = load_design_kernel_task(task_dir)
    if bundle.private_anchor and not allow_private_anchor:
        raise ValueError("cannot export a private anchor")
    root = Path(out_dir)
    if root.is_symlink():
        raise ValueError(f"Refusing a symlinked export root: {root}")
    root = root.resolve()
    dest = root / bundle.task_id
    if dest.is_symlink():
        raise ValueError(f"Refusing a symlinked export destination: {dest}")
    if dest.is_relative_to(task_dir) or task_dir.is_relative_to(dest):
        raise ValueError(f"Export destination overlaps the source task: {dest}")
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise FileExistsError(f"Export destination must be empty: {dest}")

    public = asdict(bundle)
    del public["private_anchor"], public["design_kernel_spec"]
    if bundle.language == "python":
        del public["language"]
        public["files"] = {"prompt": "prompt.md", "contract": "contract.py", "solution": "solution.py"}
    else:
        public["files"] = {
            "prompt": "prompt.md",
            "contract": _LANGUAGE_CONTRACT_FILES[bundle.language][-1],
            "solution": _LANGUAGE_SOLUTION_FILE[bundle.language],
        }
    public_files = _LANGUAGE_PUBLIC_FILES[bundle.language]
    root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".slb_export_", dir=root))
    try:
        for name, source in public_files.items():
            _copy_public(task_dir / source, staging / name)
        (staging / "task_public.json").write_text(
            json.dumps(public, indent=2, allow_nan=False) + "\n", encoding="utf-8"
        )
        # On POSIX this replaces only a nonexistent or empty directory, not a
        # symlink or a directory another exporter has already populated.
        staging.rename(dest)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return {**public, "export_dir": str(dest)}


def _error(kind: str, exc: BaseException) -> dict:
    return {"error_kind": kind, "error_message": f"{type(exc).__name__}: {exc}"[:2000]}


def _check_gate_results(gates: Any) -> None:
    if not isinstance(gates, dict) or set(gates) != set(_GATE_NAMES):
        raise ValueError("Verifier did not return the four required gates")
    for name, result in gates.items():
        if (
            not isinstance(result, dict)
            or set(result) != {"passed", "checks_run", "failure", "counterexample"}
            or type(result["passed"]) is not bool
            or type(result["checks_run"]) is not int
            or result["checks_run"] < 0
            or (result["failure"] is not None and not isinstance(result["failure"], str))
            or (result["counterexample"] is not None and not isinstance(result["counterexample"], dict))
        ):
            raise ValueError(f"Malformed verifier result for {name}")
        if result["passed"] and (
            result["checks_run"] == 0 or result["failure"] is not None or result["counterexample"] is not None
        ):
            raise ValueError(f"Incoherent successful result for {name}")


def _worker_evaluate(kernel_name: str, seed: int, language: str = "python") -> dict:
    try:
        spec = get_design_kernel(kernel_name)
    except Exception as exc:
        return {"status": "infra", **_error("KERNEL_LOAD_ERROR", exc)}
    here = Path.cwd()
    if language != "python" or hasattr(spec, "evaluate_workspace"):
        evaluator = getattr(spec, "evaluate_workspace", None)
        if evaluator is None:
            return {
                "status": "infra",
                **_error("KERNEL_EVALUATION_ERROR", ValueError(f"Kernel {kernel_name!r} has no evaluate_workspace()")),
            }
        try:
            gates = evaluator(here, seed=seed)
            _check_gate_results(gates)
            return {"status": "evaluated", "gates": gates}
        except InvalidCandidate as exc:
            return {"status": "invalid", **_error("INVALID_CANDIDATE_INTERFACE", exc)}
        except TimeoutError as exc:
            return {"status": "deadline", **_error("CANDIDATE_DEADLINE_VIOLATION", exc)}
        except BaseException as exc:
            return {"status": "infra", **_error("KERNEL_EVALUATION_ERROR", exc)}
    # Put only the staged public contract and candidate on the contestant's
    # import path, never the original task or candidate directory.
    sys.path.insert(0, str(here))
    try:
        # Preload the canonical contract; a submission importing it gets this
        # same module and dataclass identity.
        import contract  # noqa: F401
    except Exception as exc:
        return {"status": "infra", **_error("CONTRACT_IMPORT_ERROR", exc)}
    try:
        module_spec = importlib.util.spec_from_file_location("solution", here / "solution.py")
        assert module_spec is not None and module_spec.loader is not None
        candidate = importlib.util.module_from_spec(module_spec)
        sys.modules[module_spec.name] = candidate
        module_spec.loader.exec_module(candidate)
    except SyntaxError as exc:
        return {"status": "invalid", **_error("SYNTAX_ERROR", exc)}
    except BaseException as exc:
        return {"status": "invalid", **_error("CANDIDATE_IMPORT_ERROR", exc)}
    try:
        gates = spec.evaluate_module(candidate, seed=seed)
        _check_gate_results(gates)
        return {"status": "evaluated", "gates": gates}
    except InvalidCandidate as exc:
        return {"status": "invalid", **_error("INVALID_CANDIDATE_INTERFACE", exc)}
    except BaseException as exc:
        return {"status": "infra", **_error("KERNEL_EVALUATION_ERROR", exc)}


def _docker_main(*, kernel: str, seed: int, language: str) -> dict:
    """Linux Docker worker. Build and start only candidate subprocesses here."""
    stage = Path("/tmp/kernel")
    shutil.copytree("/submission", stage)
    os.chdir(stage)
    runtime = {"python": "python3", "typescript": "node", "go": "go", "rust": "rustc"}[language]
    if shutil.which(runtime) is None:
        return {"status": "infra", **_error("KERNEL_TOOLCHAIN_UNAVAILABLE", ValueError(f"Missing {runtime}"))}
    if language != "python":
        return _worker_evaluate(kernel, seed, language)
    try:
        spec = get_design_kernel(kernel)
        if hasattr(spec, "evaluate_workspace"):
            return _worker_evaluate(kernel, seed, language)
        from slb.design_kernels._python_process_bridge import evaluate_python

        sys.path.insert(0, str(stage))
        try:
            import contract
        finally:
            sys.path.pop(0)
        gates = evaluate_python(spec, contract, stage, seed)
        _check_gate_results(gates)
        return {"status": "evaluated", "gates": gates}
    except InvalidCandidate as exc:
        return {"status": "invalid", **_error("INVALID_CANDIDATE_INTERFACE", exc)}
    except TimeoutError as exc:
        return {"status": "deadline", **_error("CANDIDATE_DEADLINE_VIOLATION", exc)}
    except BaseException as exc:
        return {"status": "infra", **_error("KERNEL_EVALUATION_ERROR", exc)}


def _worker_main(kernel_name: str, seed: int, result_fd: int, language: str = "python") -> None:
    # Candidate stdout/stderr are separate from the report channel.
    with os.fdopen(result_fd, "w", encoding="utf-8") as result:
        try:
            data = json.dumps(_worker_evaluate(kernel_name, seed, language=language), allow_nan=False)
        except (TypeError, ValueError) as exc:
            data = json.dumps({"status": "infra", **_error("KERNEL_RESULT_ERROR", exc)})
        result.write(data)


_WORKER = """
import sys
src, kernel_name, seed, result_fd, language = sys.argv[1:]
sys.path.insert(0, src)
from slb.v2.track_b_kernel import _worker_main
_worker_main(kernel_name, int(seed), int(result_fd), language)
"""


def _stage_worker(root: Path) -> Path:
    # Stage the stdlib-only verifier package, not the original checkout. The
    # interpreter needs no repository path, private task path, or site hooks.
    package = root / "slb"
    worker = package / "v2"
    worker.mkdir(parents=True)
    for folder in (package, worker):
        (folder / "__init__.py").touch()
    shutil.copyfile(Path(__file__).resolve().parents[1] / "_plugin_loader.py", package / "_plugin_loader.py")
    shutil.copyfile(__file__, worker / "track_b_kernel.py")
    plugins = package / "design_kernels"
    plugins.mkdir()
    for source in (Path(__file__).resolve().parents[1] / "design_kernels").glob("*.py"):
        shutil.copyfile(source, plugins / source.name)
    from slb._plugin_loader import discover_private_plugin_files

    extra_files = discover_private_plugin_files("design_kernels")
    if extra_files:
        priv_plugins = package / "_priv_design_kernels"
        priv_plugins.mkdir()
        (priv_plugins / "__init__.py").touch()
        for stem, source in extra_files:
            shutil.copyfile(source, priv_plugins / f"{stem}.py")
    return root


def _run_worker(
    stage: Path, runner: Path, kernel: str, seed: int, deadline: float, *, language: str = "python"
) -> dict:
    with tempfile.TemporaryFile() as result:
        argv = [
            sys.executable, "-I", "-B", "-S", "-c", _WORKER,
            str(runner), kernel, str(seed), str(result.fileno()), language,
        ]
        worker_env = {"HOME": str(stage), "TMPDIR": str(stage)}
        if language != "python":
            for key in ("PATH", "LANG", "LC_ALL", "CARGO_HOME", "RUSTUP_HOME", "GOPATH", "GOCACHE", "GOMODCACHE"):
                if key in os.environ:
                    worker_env[key] = os.environ[key]
        with subprocess.Popen(
            argv, cwd=stage, env=worker_env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(result.fileno(),), start_new_session=True,
        ) as proc:
            try:
                returncode = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            finally:
                # Kill the entire session's process group, even if the leader
                # already exited and left descendants behind.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if returncode != 0:
            raise ValueError(f"Worker exited with status {returncode} without a valid result")
        result.seek(0)
        raw = result.read(_RESULT_LIMIT + 1)
        if len(raw) > _RESULT_LIMIT:
            raise ValueError("Worker result exceeds size limit")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("Worker result is not a JSON object")
        if payload.get("status") == "evaluated":
            _check_gate_results(payload.get("gates"))
        elif payload.get("status") not in ("invalid", "infra", "deadline") or not all(
            isinstance(payload.get(key), str) for key in ("error_kind", "error_message")
        ):
            raise ValueError("Unknown worker result")
        return payload


def grade_design_kernel_task(
    task_dir: Path,
    candidate_path: Path,
    *,
    max_wall_seconds: float | None = None,
    seed: int = _DEFAULT_SEED,
    sandbox: SandboxConfig | None = None,
) -> dict:
    """Grade a submission under a wall deadline; Docker never executes candidate code locally."""
    from slb.sandbox import SandboxError, resolve_docker_staging_root

    docker = sandbox is not None and sandbox.mode == "docker"
    task_dir = Path(task_dir).resolve()
    candidate_path = Path(candidate_path).absolute()
    bundle = load_design_kernel_task(task_dir)
    budget = bundle.max_wall_seconds if max_wall_seconds is None else _positive_wall_seconds(max_wall_seconds)
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    started = time.monotonic()
    gates = {
        name: {"passed": False, "checks_run": 0, "failure": None, "counterexample": None}
        for name in _GATE_NAMES
    }
    report: dict[str, Any] = {
        "task_format": "v2_design_kernel",
        "verification_mode": "v2_design_kernel",
        "task_id": bundle.task_id,
        "track": bundle.track,
        "origin_date": bundle.origin_date,
        "family": bundle.family,
        "tier": bundle.tier,
        "quadrant": bundle.quadrant,
        "isolation_mode": sandbox.isolation_mode if docker else "trusted_local_subprocess",
        "policy_overridden": budget != bundle.max_wall_seconds or seed != _DEFAULT_SEED,
        "official_eligible": False,
        "candidate_path": str(candidate_path),
        "verdict": "INCONCLUSIVE",
        "score": 0,
        "coverage": [],
        "termination_reason": "INFRA_ERROR",
        "error_kind": None,
        "error_message": None,
        "lint": [],
        "counterexample": None,
    }
    try:
        staging_root = resolve_docker_staging_root(sandbox) if docker else None
        with tempfile.TemporaryDirectory(prefix="slb_design_kernel_", dir=staging_root) as temp:
            root = Path(temp).resolve()
            stage = root / "submission"
            stage.mkdir()
            for rel_contract in _LANGUAGE_CONTRACT_FILES[bundle.language]:
                _copy_public(task_dir / rel_contract, stage / rel_contract)
            for rel_harness in _LANGUAGE_HARNESS_FILES[bundle.language]:
                harness_src = task_dir / rel_harness
                if harness_src.is_file():
                    _copy_public(harness_src, stage / rel_harness)
            if docker and bundle.language == "python" and not (task_dir / "harness.py").is_file():
                bridge = Path(__file__).resolve().parents[1] / "design_kernels" / "_python_process_bridge.py"
                _copy_public(bridge, stage / "_slb_python.py")
            sol_rel = _LANGUAGE_SOLUTION_FILE[bundle.language]
            try:
                if candidate_path.is_file():
                    dst = stage / sol_rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if docker:
                        _copy_public(candidate_path, dst)
                    else:
                        shutil.copyfile(candidate_path, dst)
                elif bundle.language != "python" and candidate_path.is_dir():
                    sol_candidate = candidate_path / sol_rel
                    if not sol_candidate.is_file():
                        sol_candidate = candidate_path / Path(sol_rel).name
                    if not sol_candidate.is_file():
                        raise ValueError(f"Candidate directory missing {sol_rel}")
                    dst = stage / sol_rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if docker:
                        if candidate_path.is_symlink() or sol_candidate.resolve() != sol_candidate:
                            raise ValueError("Docker candidate path contains a symlink")
                        _copy_public(sol_candidate, dst)
                    else:
                        shutil.copyfile(sol_candidate, dst)
                else:
                    raise ValueError(f"Candidate must be a regular {bundle.language} file")
            except (OSError, ValueError) as exc:
                payload = {"status": "invalid", **_error("CANDIDATE_FILE_ERROR", exc)}
            else:
                report["verifier_revision"] = bundle.verifier_revision()
                report["submission_sha256"] = hashlib.sha256(dst.read_bytes()).hexdigest()
                if docker:
                    from slb.v2._docker_worker import run_docker_worker, worker_sources

                    payload = run_docker_worker(
                        sandbox, stage, module=__name__, sources=worker_sources("design_kernels", Path(__file__)),
                        kwargs={"kernel": bundle.design_kernel_spec, "seed": seed, "language": bundle.language},
                        deadline=started + budget, tmpfs_exec=bundle.language in {"go", "rust"},
                    )
                    if payload.get("status") == "evaluated":
                        _check_gate_results(payload.get("gates"))
                    report["official_eligible"] = sandbox.is_official_isolation and not report["policy_overridden"]
                else:
                    runner = _stage_worker(root / "runner")
                    payload = _run_worker(stage, runner, bundle.design_kernel_spec, seed, started + budget,
                                          language=bundle.language)
    except (subprocess.TimeoutExpired, TimeoutError):
        report.update(
            verdict="FAIL",
            termination_reason="CANDIDATE_DEADLINE_VIOLATION",
            error_kind="CANDIDATE_DEADLINE_VIOLATION",
            error_message=f"Candidate worker exceeded the {budget:g}s wall-clock deadline",
        )
    except (SandboxError, OSError, ValueError, NotImplementedError) as exc:
        report.update(_error("KERNEL_WORKER_ERROR", exc))
    else:
        if payload["status"] == "evaluated":
            gates = payload["gates"]
            n = gates["gate4_fuzz_interleaving"]["checks_run"]
            # Legacy scoring accepts SAMPLED but not a v2 four-gate coverage
            # token; represent that verification separately in stats below.
            if n:
                report["coverage"].append(f"SAMPLED({n})")
            failed = next((name for name in _GATE_NAMES if not gates[name]["passed"]), None)
            if failed is None:
                report.update(verdict="PASS", score=1, termination_reason="COMPLETED")
            else:
                result = gates[failed]
                report.update(
                    verdict="FAIL",
                    termination_reason="COUNTEREXAMPLE_FOUND",
                    error_kind="GATE_FAILED",
                    error_message=result["failure"],
                    counterexample={**(result["counterexample"] or {}), "gate": failed},
                )
        else:
            report.update(error_kind=payload["error_kind"], error_message=payload["error_message"])
            if payload["status"] == "invalid":
                report.update(verdict="INVALID", termination_reason="COMPLETED")
            elif payload["status"] == "deadline":
                report.update(verdict="FAIL", termination_reason="CANDIDATE_DEADLINE_VIOLATION")
            else:
                report["official_eligible"] = False
    report["stats"] = {
        "gates": gates,
        "seed": seed,
        "verification": "DESIGN_4GATE_VERIFIED" if report["verdict"] == "PASS" else None,
        "elapsed_seconds": time.monotonic() - started,
    }
    return report
