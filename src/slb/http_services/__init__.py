"""Registry for Track C real HTTP/SQLite verification plugins."""

from __future__ import annotations

import importlib
import pkgutil
from typing import TYPE_CHECKING, Callable, Protocol, TypeVar

if TYPE_CHECKING:
    from slb.v2.track_c_http import HttpServiceContext


class HttpServiceSpec(Protocol):
    max_in_flight: int
    crash_scenarios: tuple[str, ...]

    def functional(self, ctx: HttpServiceContext) -> None: ...
    def concurrent(self, ctx: HttpServiceContext) -> None: ...
    def crash_recovery(self, ctx: HttpServiceContext) -> None: ...


_SpecFactory = TypeVar("_SpecFactory", bound=Callable[[], HttpServiceSpec])
_REGISTRY: dict[str, Callable[[], HttpServiceSpec]] = {}


def register_http_service(name: str) -> Callable[[_SpecFactory], _SpecFactory]:
    """Register a class or zero-argument factory for an HTTP verification spec."""
    if not name or name.strip() != name:
        raise ValueError("HTTP service spec name must be a canonical nonempty string")

    def register(factory: _SpecFactory) -> _SpecFactory:
        if name in _REGISTRY:
            raise ValueError(f"duplicate HTTP service spec: {name!r}")
        _REGISTRY[name] = factory
        return factory

    return register


def list_http_services() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))


def get_http_service(name: str) -> HttpServiceSpec:
    try:
        factory = _REGISTRY[name]
    except KeyError as exc:
        raise ValueError(f"unknown HTTP service spec {name!r}; known specs: {list_http_services()}") from exc
    return factory()


def discover_http_services() -> tuple[str, ...]:
    for module in sorted(pkgutil.iter_modules(__path__), key=lambda entry: entry.name):
        if not module.ispkg and not module.name.startswith("_"):
            importlib.import_module(f"{__name__}.{module.name}")
    return list_http_services()


discover_http_services()
