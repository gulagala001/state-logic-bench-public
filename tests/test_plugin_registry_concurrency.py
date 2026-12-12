"""Barrier-synchronized concurrency and atomic publication tests for plugin registries."""

from __future__ import annotations

import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from slb import design_kernels, program_services


@pytest.fixture
def isolated_private_plugins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Set up an isolated SLB_PRIVATE_PLUGINS_DIR and clean up synthetic modules/entries afterward."""
    prog_dir = tmp_path / "program_services"
    kern_dir = tmp_path / "design_kernels"
    prog_dir.mkdir()
    kern_dir.mkdir()
    monkeypatch.setenv("SLB_PRIVATE_PLUGINS_DIR", str(tmp_path))

    before_prog = set(program_services._STORE._entries)
    before_kern = set(design_kernels._STORE._entries)
    before_prog_files = set(program_services._STORE._loaded_files)
    before_kern_files = set(design_kernels._STORE._loaded_files)
    before_prog_owners = dict(program_services._STORE._mod_owners)
    before_kern_owners = dict(design_kernels._STORE._mod_owners)
    before_mods = set(sys.modules)

    yield prog_dir, kern_dir

    with program_services._STORE._lock:
        for k in set(program_services._STORE._entries) - before_prog:
            program_services._STORE._entries.pop(k, None)
        program_services._STORE._loaded_files.intersection_update(before_prog_files)
        program_services._STORE._mod_owners.clear()
        program_services._STORE._mod_owners.update(before_prog_owners)
    with design_kernels._STORE._lock:
        for k in set(design_kernels._STORE._entries) - before_kern:
            design_kernels._STORE._entries.pop(k, None)
        design_kernels._STORE._loaded_files.intersection_update(before_kern_files)
        design_kernels._STORE._mod_owners.clear()
        design_kernels._STORE._mod_owners.update(before_kern_owners)
    for mod_name in list(set(sys.modules) - before_mods):
        if mod_name.startswith(("slb_private_program_service_", "slb_private_design_kernel_")):
            sys.modules.pop(mod_name, None)


def test_cross_registry_concurrent_discovery_does_not_deadlock(isolated_private_plugins):
    """Two plugins discovering across registries simultaneously at a barrier must never deadlock."""
    prog_dir, kern_dir = isolated_private_plugins
    barrier = threading.Barrier(2, timeout=5.0)
    barrier2 = threading.Barrier(2, timeout=5.0)
    shared = {"barrier": barrier, "barrier2": barrier2, "prog_saw_kernels": None, "kern_saw_progs": None}
    sys.modules["_slb_test_cross_shared"] = shared  # type: ignore[assignment]
    try:
        (prog_dir / "cross_p.py").write_text(
            """
import sys
from slb import design_kernels, program_services

shared = sys.modules["_slb_test_cross_shared"]

class _Spec:
    name = "_test_cross_prog"
    max_in_flight = 1
    crash_scenarios = ()
    def functional(self, ctx): pass
    def concurrent(self, ctx): pass
    def crash_recovery(self, ctx): pass

program_services.register_program_service(_Spec())
shared["barrier"].wait()
shared["prog_saw_kernels"] = design_kernels.list_design_kernels()
shared["barrier2"].wait()
""",
            encoding="utf-8",
        )
        (kern_dir / "cross_k.py").write_text(
            """
import sys
from slb import design_kernels, program_services

shared = sys.modules["_slb_test_cross_shared"]

@design_kernels.register_design_kernel("_test_cross_kern")
class _Kernel:
    name = "_test_cross_kern"
    def evaluate_module(self, candidate_module, *, seed=1): return {}

shared["barrier"].wait()
shared["kern_saw_progs"] = program_services.list_program_services()
shared["barrier2"].wait()
""",
            encoding="utf-8",
        )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(program_services.list_program_services)
            f2 = pool.submit(design_kernels.list_design_kernels)
            res_p = f1.result(timeout=5.0)
            res_k = f2.result(timeout=5.0)

        assert "_test_cross_prog" in res_p
        assert "_test_cross_kern" in res_k
        assert "_test_cross_kern" not in shared["prog_saw_kernels"]
        assert "_test_cross_prog" not in shared["kern_saw_progs"]
    finally:
        sys.modules.pop("_slb_test_cross_shared", None)


def test_recursive_lookup_does_not_expose_unpublished_plugin(isolated_private_plugins):
    """Recursive list_* during plugin exec_module sees only already-published plugins."""
    prog_dir, _ = isolated_private_plugins
    shared = {"during": None}
    sys.modules["_slb_test_rec_shared"] = shared  # type: ignore[assignment]
    try:
        (prog_dir / "rec_p.py").write_text(
            """
import sys
from slb import program_services

class _Spec:
    name = "_test_rec_prog"
    max_in_flight = 1
    crash_scenarios = ()
    def functional(self, ctx): pass
    def concurrent(self, ctx): pass
    def crash_recovery(self, ctx): pass

program_services.register_program_service(_Spec())
sys.modules["_slb_test_rec_shared"]["during"] = program_services.list_program_services()
""",
            encoding="utf-8",
        )
        after = program_services.list_program_services()
        assert "_test_rec_prog" not in shared["during"]
        assert "_test_rec_prog" in after
    finally:
        sys.modules.pop("_slb_test_rec_shared", None)


def test_concurrent_lookup_waits_for_plugin_module_completion(isolated_private_plugins):
    """A concurrent get_design_kernel caller must never instantiate a factory before module init finishes."""
    _, kern_dir = isolated_private_plugins
    registered_ev = threading.Event()
    proceed_ev = threading.Event()
    shared = {"registered": registered_ev, "proceed": proceed_ev, "ready": False}
    sys.modules["_slb_test_pub_shared"] = shared  # type: ignore[assignment]
    try:
        (kern_dir / "staged_k.py").write_text(
            """
import sys
from slb import design_kernels

shared = sys.modules["_slb_test_pub_shared"]

@design_kernels.register_design_kernel("_test_staged_kern")
class _Kernel:
    name = "_test_staged_kern"
    def __init__(self):
        self.was_ready = shared["ready"]
    def evaluate_module(self, candidate_module, *, seed=1): return {}

shared["registered"].set()
assert shared["proceed"].wait(timeout=5.0)
shared["ready"] = True
""",
            encoding="utf-8",
        )

        with ThreadPoolExecutor(max_workers=2) as pool:
            loader = pool.submit(design_kernels.list_design_kernels)
            assert registered_ev.wait(timeout=5.0)
            # Launch external lookup while module has registered its factory but has not finished initializing.
            reader = pool.submit(design_kernels.get_design_kernel, "_test_staged_kern")
            time.sleep(0.05)
            assert not reader.done(), "reader instantiated factory before plugin module finished executing"
            proceed_ev.set()
            assert "_test_staged_kern" in loader.result(timeout=5.0)
            instance = reader.result(timeout=5.0)
            assert instance.was_ready is True
    finally:
        sys.modules.pop("_slb_test_pub_shared", None)


def test_failed_plugin_import_rolls_back_and_retries_cleanly(isolated_private_plugins):
    """An exception during private plugin execution must not leak registrations or poison sys.modules."""
    prog_dir, kern_dir = isolated_private_plugins
    state = {"fail_prog": True, "fail_kern": True}
    sys.modules["_slb_test_fail_state"] = state  # type: ignore[assignment]
    try:
        (prog_dir / "flaky_p.py").write_text(
            """
import sys
from slb import program_services

class _Spec:
    name = "_test_flaky_prog"
    max_in_flight = 1
    crash_scenarios = ()
    def functional(self, ctx): pass
    def concurrent(self, ctx): pass
    def crash_recovery(self, ctx): pass

program_services.register_program_service(_Spec())
if sys.modules["_slb_test_fail_state"]["fail_prog"]:
    raise RuntimeError("transient program plugin failure")
""",
            encoding="utf-8",
        )
        (kern_dir / "flaky_k.py").write_text(
            """
import sys
from slb import design_kernels

@design_kernels.register_design_kernel("_test_flaky_kern")
class _Kernel:
    name = "_test_flaky_kern"
    def evaluate_module(self, candidate_module, *, seed=1): return {}

if sys.modules["_slb_test_fail_state"]["fail_kern"]:
    raise RuntimeError("transient kernel plugin failure")
""",
            encoding="utf-8",
        )

        with pytest.raises(RuntimeError, match="transient program plugin failure"):
            program_services.list_program_services()
        assert "_test_flaky_prog" not in program_services._STORE._entries
        assert "slb_private_program_service_flaky_p" not in sys.modules

        with pytest.raises(RuntimeError, match="transient kernel plugin failure"):
            design_kernels.list_design_kernels()
        assert "_test_flaky_kern" not in design_kernels._STORE._entries
        assert "slb_private_design_kernel_flaky_k" not in sys.modules

        state["fail_prog"] = False
        state["fail_kern"] = False
        assert "_test_flaky_prog" in program_services.list_program_services()
        assert "_test_flaky_kern" in design_kernels.list_design_kernels()
        assert program_services.get_program_service("_test_flaky_prog").name == "_test_flaky_prog"
        assert design_kernels.get_design_kernel("_test_flaky_kern").name == "_test_flaky_kern"
    finally:
        sys.modules.pop("_slb_test_fail_state", None)


def test_docker_worker_sources_bundle_plugin_loader(tmp_path: Path):
    from slb.v2._docker_worker import worker_sources
    from slb.v2 import track_b_kernel, track_c_program

    for pkg, entry in (
        ("program_services", Path(track_c_program.__file__)),
        ("design_kernels", Path(track_b_kernel.__file__)),
    ):
        sources = worker_sources(pkg, entry)
        assert "slb._plugin_loader" in sources
        assert f"slb.{pkg}" in sources

    staged = track_b_kernel._stage_worker(tmp_path / "runner")
    assert (staged / "slb" / "_plugin_loader.py").is_file()


def test_cross_registry_failed_plugin_rolls_back_all_registries(isolated_private_plugins):
    """If a program plugin registers a design kernel and raises, the kernel must not leak."""
    prog_dir, _ = isolated_private_plugins
    state = {"fail": True}
    sys.modules["_slb_test_cross_rb"] = state  # type: ignore[assignment]
    try:
        (prog_dir / "cross_rb.py").write_text(
            """
import sys
from slb import design_kernels, program_services

@design_kernels.register_design_kernel("_test_cross_rb_kern")
class _Kernel:
    name = "_test_cross_rb_kern"
    def evaluate_module(self, candidate_module, *, seed=1): return {}

class _Spec:
    name = "_test_cross_rb_prog"
    max_in_flight = 1
    crash_scenarios = ()
    def functional(self, ctx): pass
    def concurrent(self, ctx): pass
    def crash_recovery(self, ctx): pass

program_services.register_program_service(_Spec())
if sys.modules["_slb_test_cross_rb"]["fail"]:
    raise RuntimeError("cross-registry rollback test failure")
""",
            encoding="utf-8",
        )
        with pytest.raises(RuntimeError, match="cross-registry rollback test failure"):
            program_services.list_program_services()
        assert "_test_cross_rb_prog" not in program_services._STORE._entries
        assert "_test_cross_rb_kern" not in design_kernels._STORE._entries

        state["fail"] = False
        assert "_test_cross_rb_prog" in program_services.list_program_services()
        assert "_test_cross_rb_kern" in design_kernels.list_design_kernels()
    finally:
        sys.modules.pop("_slb_test_cross_rb", None)


def test_distinct_plugin_roots_with_same_filename_do_not_collide(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Two directories in SLB_PRIVATE_PLUGINS_DIR with the same filename load independently."""
    import os

    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    (root_a / "design_kernels").mkdir(parents=True)
    (root_b / "design_kernels").mkdir(parents=True)
    (root_a / "design_kernels" / "same.py").write_text(
        """
from slb import design_kernels

@design_kernels.register_design_kernel("_test_same_a")
class _A:
    name = "_test_same_a"
    def evaluate_module(self, candidate_module, *, seed=1): return {}
""",
        encoding="utf-8",
    )
    (root_b / "design_kernels" / "same.py").write_text(
        """
from slb import design_kernels

@design_kernels.register_design_kernel("_test_same_b")
class _B:
    name = "_test_same_b"
    def evaluate_module(self, candidate_module, *, seed=1): return {}
""",
        encoding="utf-8",
    )
    before = set(design_kernels._STORE._entries)
    before_files = set(design_kernels._STORE._loaded_files)
    before_owners = dict(design_kernels._STORE._mod_owners)
    before_mods = set(sys.modules)
    monkeypatch.setenv("SLB_PRIVATE_PLUGINS_DIR", f"{root_a}{os.pathsep}{root_b}")
    try:
        names = design_kernels.list_design_kernels()
        assert "_test_same_a" in names and "_test_same_b" in names
    finally:
        with design_kernels._STORE._lock:
            for k in set(design_kernels._STORE._entries) - before:
                design_kernels._STORE._entries.pop(k, None)
            design_kernels._STORE._loaded_files.intersection_update(before_files)
            design_kernels._STORE._mod_owners.clear()
            design_kernels._STORE._mod_owners.update(before_owners)
        for mod_name in list(set(sys.modules) - before_mods):
            if mod_name.startswith("slb_private_design_kernel_"):
                sys.modules.pop(mod_name, None)


def test_duplicate_design_kernel_same_object_rejected_at_commit(isolated_private_plugins):
    """allow_same=False policy for design_kernels is enforced even when committing the identical object."""
    _, kern_dir = isolated_private_plugins
    shared_factory = type("_DupKernel", (), {"name": "_test_dup_obj", "evaluate_module": lambda self, m, seed=1: {}})
    sys.modules["_slb_test_dup_obj"] = shared_factory  # type: ignore[assignment]
    try:
        (kern_dir / "dup_a.py").write_text(
            "import sys\nfrom slb import design_kernels\n"
            "design_kernels.register_design_kernel('_test_dup_obj')(sys.modules['_slb_test_dup_obj'])\n",
            encoding="utf-8",
        )
        (kern_dir / "dup_b.py").write_text(
            "import sys\nfrom slb import design_kernels\n"
            "design_kernels.register_design_kernel('_test_dup_obj')(sys.modules['_slb_test_dup_obj'])\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Duplicate design kernel"):
            design_kernels.list_design_kernels()
    finally:
        sys.modules.pop("_slb_test_dup_obj", None)


def test_cold_import_and_import_lock_cycle_in_fresh_subprocess(tmp_path: Path):
    """Cold import with failing private plugin preserves built-ins; helper import-lock cycle does not deadlock."""
    import os
    import subprocess

    prog_dir = tmp_path / "program_services"
    helper_dir = tmp_path / "helpers"
    prog_dir.mkdir()
    helper_dir.mkdir()

    # Subprocess 1: cold import with a broken private plugin must still retain all built-ins on retry.
    flag = tmp_path / "fail.flag"
    flag.write_text("1")
    (prog_dir / "cold_fail.py").write_text(
        f"""
from pathlib import Path
from slb import program_services

class _Spec:
    name = "_cold_ok"
    max_in_flight = 1
    crash_scenarios = ()
    def functional(self, ctx): pass
    def concurrent(self, ctx): pass
    def crash_recovery(self, ctx): pass

program_services.register_program_service(_Spec())
if Path({str(flag)!r}).exists():
    raise RuntimeError("cold boom")
""",
        encoding="utf-8",
    )
    env = {**os.environ, "SLB_PRIVATE_PLUGINS_DIR": str(tmp_path)}
    script1 = f"""
from pathlib import Path
from slb import design_kernels, program_services

# Package import itself succeeds and has built-ins even while private plugin is broken.
assert "ts_payment_outbox" in program_services._STORE.snapshot_names()
assert len(design_kernels._STORE.snapshot_names()) >= 20
try:
    program_services.list_program_services()
    raise AssertionError("expected cold boom")
except RuntimeError as exc:
    assert "cold boom" in str(exc)
Path({str(flag)!r}).unlink()
names = program_services.list_program_services()
assert "ts_payment_outbox" in names and "_cold_ok" in names
"""
    res1 = subprocess.run([sys.executable, "-c", script1], env=env, capture_output=True, text=True, timeout=20)
    assert res1.returncode == 0, res1.stderr

    # Subprocess 2: plugin imports helper while another thread imports helper which calls list_program_services.
    (prog_dir / "cold_fail.py").unlink()
    (helper_dir / "cycle_helper.py").write_text(
        """
import sys
from slb import program_services
sys.modules["_cycle_barrier"].wait()
_ = program_services.list_program_services()
VALUE = 42
""",
        encoding="utf-8",
    )
    (prog_dir / "uses_helper.py").write_text(
        """
import sys
from slb import program_services
sys.modules["_cycle_barrier"].wait()
import cycle_helper

class _Spec:
    name = "_cycle_ok"
    max_in_flight = 1
    crash_scenarios = ()
    def functional(self, ctx): pass
    def concurrent(self, ctx): pass
    def crash_recovery(self, ctx): pass

assert cycle_helper.VALUE == 42
program_services.register_program_service(_Spec())
""",
        encoding="utf-8",
    )
    script2 = f"""
import sys, threading
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, {str(helper_dir)!r})
sys.modules["_cycle_barrier"] = threading.Barrier(2, timeout=5.0)
from slb import program_services

with ThreadPoolExecutor(max_workers=2) as pool:
    f1 = pool.submit(program_services.list_program_services)
    f2 = pool.submit(__import__, "cycle_helper")
    assert "_cycle_ok" in f1.result(timeout=10.0)
    assert f2.result(timeout=10.0).VALUE == 42
"""
    res2 = subprocess.run([sys.executable, "-c", script2], env=env, capture_output=True, text=True, timeout=20)
    assert res2.returncode == 0, res2.stderr
