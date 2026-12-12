"""Registry for v2 Track C multi-file / non-HTTP program service verifiers (`v2_cli_daemon`)."""

from __future__ import annotations

import importlib
import pkgutil
from typing import Protocol

from slb._plugin_loader import PluginRegistry


class ProgramServiceSpec(Protocol):
    """Black-box verifier contract for multi-file CLI / daemon Track C tasks."""

    name: str
    max_in_flight: int
    crash_scenarios: tuple[str, ...]

    def functional(self, ctx) -> None: ...

    def concurrent(self, ctx) -> None: ...

    def crash_recovery(self, ctx) -> None: ...


_STORE: PluginRegistry[ProgramServiceSpec] = PluginRegistry(
    subdir="program_services",
    module_prefix="slb_private_program_service",
    label="program service verifier name",
)
_REGISTRY: dict[str, ProgramServiceSpec] = _STORE._entries
_DISCOVERED = False


def register_program_service(spec: ProgramServiceSpec) -> ProgramServiceSpec:
    return _STORE.register(spec.name, spec, allow_same=True)


def _load_extra_plugin_dirs() -> None:
    _STORE.load_extra_plugin_dirs()


def _discover_builtins() -> None:
    global _DISCOVERED
    if not _DISCOVERED:
        for info in sorted(pkgutil.iter_modules(__path__), key=lambda item: item.name):
            if not info.ispkg and not info.name.startswith("_"):
                importlib.import_module(f"{__name__}.{info.name}")
        _DISCOVERED = True


def _discover() -> None:
    _discover_builtins()
    _load_extra_plugin_dirs()


def get_program_service(name: str) -> ProgramServiceSpec:
    spec = _STORE.get_published(name)
    if spec is None:
        _discover()
        spec = _STORE.get_published(name)
    if spec is None:
        raise KeyError(f"Unknown program service verifier {name!r}; registered={list(_STORE.snapshot_names())}")
    return spec


def list_program_services() -> tuple[str, ...]:
    _discover()
    return _STORE.snapshot_names()


# Discover trusted built-in modules at package import time, keeping fallible
# private plugin discovery out of module initialization so a bad private plugin
# can never poison cold-import retries.
_discover_builtins()
