"""Plugin registry for v2 Track B design-kernel verifiers."""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable
from typing import Any, Protocol, TypeVar

from slb._plugin_loader import PluginRegistry

__all__ = [
    "DesignKernelSpec",
    "InvalidCandidate",
    "discover_design_kernels",
    "get_design_kernel",
    "list_design_kernels",
    "register_design_kernel",
]


class InvalidCandidate(ValueError):
    """The submission could not be loaded or does not implement the public API."""


class DesignKernelSpec(Protocol):
    name: str

    def evaluate_module(self, candidate_module: Any, *, seed: int = 20261124) -> dict:
        """Return the safety, usability, self-healing and interleaving gate results."""
        ...


_Factory = TypeVar("_Factory", bound=Callable[[], DesignKernelSpec])
_STORE: PluginRegistry[Callable[[], DesignKernelSpec]] = PluginRegistry(
    subdir="design_kernels",
    module_prefix="slb_private_design_kernel",
    label="design kernel",
)
_REGISTRY: dict[str, Callable[[], DesignKernelSpec]] = _STORE._entries


def register_design_kernel(name: str) -> Callable[[_Factory], _Factory]:
    """Register a no-argument verifier class or factory without wrapping it."""
    if not isinstance(name, str) or not name or name != name.strip():
        raise ValueError(f"Invalid design-kernel name: {name!r}")

    def register(factory: _Factory) -> _Factory:
        _STORE.register(name, factory, allow_same=False)
        return factory

    return register


def _load_extra_plugin_dirs() -> None:
    _STORE.load_extra_plugin_dirs()


def _discover_builtins() -> None:
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda item: item.name):
        if not info.ispkg and not info.name.startswith("_"):
            importlib.import_module(f"{__name__}.{info.name}")


def list_design_kernels() -> tuple[str, ...]:
    _load_extra_plugin_dirs()
    return _STORE.snapshot_names()


def discover_design_kernels() -> tuple[str, ...]:
    """Import non-private sibling plugin modules in a deterministic order."""
    _discover_builtins()
    _load_extra_plugin_dirs()
    return _STORE.snapshot_names()


def get_design_kernel(name: str) -> DesignKernelSpec:
    """Instantiate a fresh registered verifier."""
    factory = _STORE.get_published(name)
    if factory is None:
        _load_extra_plugin_dirs()
        factory = _STORE.get_published(name)
    if factory is None:
        raise ValueError(f"Unknown design kernel: {name!r}")
    spec = factory()
    if spec.name != name:
        raise ValueError(f"Design kernel {name!r} declared a different name: {spec.name!r}")
    return spec


# Keep fallible private plugin discovery out of module initialization so a bad
# private plugin cannot leave built-in kernels unregistered on cold retry.
_discover_builtins()
