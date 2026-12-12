"""Thread-safe, deadlock-free private plugin loader with atomic publication.

Plugin code is always executed outside any registry lock so cross-registry
discovery cannot deadlock. Registrations made while a private plugin module is
executing are staged in a per-thread transaction spanning all registries and
committed atomically only after `exec_module` succeeds; exceptions discard all
staged entries across every registry and remove only the failed module object
from `sys.modules` so later retries are never poisoned.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib._bootstrap as _importlib_bootstrap
import importlib.util
import os
import pkgutil
import sys
import threading
from pathlib import Path
from typing import Any, Generic, TypeVar


def discover_private_plugin_files(subdir: str) -> tuple[tuple[str, Path], ...]:
    """Return containment-checked `(unique_module_stem, path)` pairs from SLB_PRIVATE_PLUGINS_DIR.

    Rejects symlinked roots, subdirectories, and leaf `.py` files; disambiguates colliding stems
    deterministically by resolved path hash so host and Docker workers see identical plugin sets.
    """
    raw = os.environ.get("SLB_PRIVATE_PLUGINS_DIR", "").strip()
    if not raw:
        return ()
    seen_resolved: set[str] = set()
    used_stems: set[str] = set()
    found: list[tuple[str, Path]] = []
    for item in raw.split(os.pathsep):
        if not item.strip():
            continue
        base = Path(item).expanduser()
        if base.is_symlink() or not base.is_dir():
            continue
        candidate_sub = base / subdir
        if candidate_sub.is_symlink():
            continue
        if candidate_sub.exists():
            if not candidate_sub.is_dir():
                continue
            sub = candidate_sub
        else:
            sub = base
        for py_file in sorted(sub.glob("*.py")):
            if py_file.name.startswith("_") or py_file.is_symlink() or not py_file.is_file():
                continue
            resolved = str(py_file.resolve())
            if resolved in seen_resolved:
                continue
            seen_resolved.add(resolved)
            stem = py_file.stem
            if stem in used_stems:
                digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]
                candidate_stem = f"{stem}_{digest}"
                suffix_n = 1
                while candidate_stem in used_stems:
                    candidate_stem = f"{stem}_{digest}_{suffix_n}"
                    suffix_n += 1
                stem = candidate_stem
            used_stems.add(stem)
            found.append((stem, py_file))
    return tuple(found)


def compute_private_plugins_digest(subdir: str) -> str | None:
    """Compute a deterministic SHA-256 over all discovered private plugin files for cache invalidation."""
    files = discover_private_plugin_files(subdir)
    if not files:
        return None
    h = hashlib.sha256()
    for stem, path in files:
        data = path.read_bytes()
        h.update(stem.encode("utf-8"))
        h.update(b"\0")
        h.update(hashlib.sha256(data).hexdigest().encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()

T = TypeVar("T")

_THREAD_STATE = threading.local()


def _active_depth() -> int:
    return getattr(_THREAD_STATE, "active_plugin_depth", 0)


def _current_tx() -> dict[PluginRegistry[Any], dict[str, tuple[Any, bool]]] | None:
    return getattr(_THREAD_STATE, "tx", None)


def _holds_import_lock() -> bool:
    """Return True if the calling thread currently holds any Python module import lock."""
    tid = threading.get_ident()
    locks = getattr(_importlib_bootstrap, "_module_locks", None)
    if not isinstance(locks, dict):
        return False
    for ref in list(locks.values()):
        lock = ref()
        if lock is not None and getattr(lock, "owner", None) == tid:
            return True
    return False


class PluginRegistry(Generic[T]):
    """In-memory registry supporting cross-registry atomic staged publication."""

    def __init__(self, *, subdir: str, module_prefix: str, label: str) -> None:
        self._subdir = subdir
        self._module_prefix = module_prefix
        self._label = label
        self._lock = threading.Lock()
        self._entries: dict[str, T] = {}
        self._loaded_files: set[str] = set()
        self._in_progress: dict[str, threading.Event] = {}
        self._mod_owners: dict[str, str] = {}

    def _check_duplicate_locked(self, name: str, entry: T, *, allow_same: bool) -> None:
        existing = self._entries.get(name)
        if existing is not None and not (allow_same and existing is entry):
            raise ValueError(f"Duplicate {self._label}: {name!r}")

    def register(self, name: str, entry: T, *, allow_same: bool = False) -> T:
        tx = _current_tx()
        if tx is not None:
            staged = tx.setdefault(self, {})
            prior = staged.get(name)
            if prior is not None:
                prior_entry, _ = prior
                if not (allow_same and prior_entry is entry):
                    raise ValueError(f"Duplicate {self._label}: {name!r}")
            with self._lock:
                self._check_duplicate_locked(name, entry, allow_same=allow_same)
            staged[name] = (entry, allow_same)
            return entry

        with self._lock:
            self._check_duplicate_locked(name, entry, allow_same=allow_same)
            self._entries[name] = entry
            return entry

    def get_published(self, name: str) -> T | None:
        with self._lock:
            return self._entries.get(name)

    def snapshot_names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._entries))

    def load_extra_plugin_dirs(self) -> None:
        # 1. Load lazily staged worker private plugins (Docker/staged subprocess) without polluting builtins.
        priv_pkg_name = f"slb._priv_{self._subdir}"
        try:
            priv_pkg = importlib.import_module(priv_pkg_name)
        except ModuleNotFoundError:
            priv_pkg = None
        if priv_pkg is not None and hasattr(priv_pkg, "__path__"):
            for info in sorted(pkgutil.iter_modules(priv_pkg.__path__), key=lambda item: item.name):
                if not info.ispkg and not info.name.startswith("_"):
                    importlib.import_module(f"{priv_pkg_name}.{info.name}")
        # 2. Load host-side private plugins from SLB_PRIVATE_PLUGINS_DIR via the shared manifest helper.
        for _, py_file in discover_private_plugin_files(self._subdir):
            self._load_file(py_file)

    def _allocate_module_name_locked(self, py_file: Path, resolved: str) -> str | None:
        base_name = f"{self._module_prefix}_{py_file.stem}"
        existing_mod = sys.modules.get(base_name)
        if existing_mod is not None and getattr(existing_mod, "__file__", None) == resolved:
            self._loaded_files.add(resolved)
            self._mod_owners[base_name] = resolved
            return None
        owner = self._mod_owners.get(base_name)
        if existing_mod is None and (owner is None or owner == resolved):
            self._mod_owners[base_name] = resolved
            return base_name
        digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]
        unique_name = f"{base_name}_{digest}"
        existing_unique = sys.modules.get(unique_name)
        if existing_unique is not None and getattr(existing_unique, "__file__", None) == resolved:
            self._loaded_files.add(resolved)
            self._mod_owners[unique_name] = resolved
            return None
        self._mod_owners[unique_name] = resolved
        return unique_name

    def _load_file(self, py_file: Path) -> None:
        resolved = str(py_file.resolve())
        mod_name: str | None = None

        while True:
            wait_event: threading.Event | None = None
            with self._lock:
                if resolved in self._loaded_files:
                    return
                wait_event = self._in_progress.get(resolved)
                if wait_event is None:
                    mod_name = self._allocate_module_name_locked(py_file, resolved)
                    if mod_name is None:
                        return
                    self._in_progress[resolved] = threading.Event()
                    break

            # Avoid deadlocks when the calling thread already holds an active
            # plugin load frame or any Python module import lock.
            if _active_depth() > 0 or _holds_import_lock():
                return
            wait_event.wait()

        assert mod_name is not None
        prev_tx = _current_tx()
        prev_depth = _active_depth()
        tx: dict[PluginRegistry[Any], dict[str, tuple[Any, bool]]] = {}
        _THREAD_STATE.tx = tx
        _THREAD_STATE.active_plugin_depth = prev_depth + 1
        mod = None
        succeeded = False
        try:
            spec = importlib.util.spec_from_file_location(mod_name, py_file)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)

            # Commit all staged registrations across all touched registries
            # atomically in canonical lock order to prevent AB-BA lock inversion.
            touched = sorted(set(tx.keys()) | {self}, key=id)
            with contextlib.ExitStack() as stack:
                for reg in touched:
                    stack.enter_context(reg._lock)
                for reg, staged in tx.items():
                    for name, (entry, allow_same) in staged.items():
                        reg._check_duplicate_locked(name, entry, allow_same=allow_same)
                for reg, staged in tx.items():
                    for name, (entry, _) in staged.items():
                        reg._entries[name] = entry
                self._loaded_files.add(resolved)
            succeeded = True
        finally:
            _THREAD_STATE.tx = prev_tx
            _THREAD_STATE.active_plugin_depth = prev_depth
            with self._lock:
                ev = self._in_progress.pop(resolved, None)
                if not succeeded:
                    if mod is not None and sys.modules.get(mod_name) is mod:
                        sys.modules.pop(mod_name, None)
                    if self._mod_owners.get(mod_name) == resolved:
                        self._mod_owners.pop(mod_name, None)
            if ev is not None:
                ev.set()
