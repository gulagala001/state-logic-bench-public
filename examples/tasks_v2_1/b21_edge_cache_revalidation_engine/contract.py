"""External origin metadata, world operations, and the contestant entry point."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class OriginResponse:
    """Successful body and nonnegative cache lifetimes (seconds, from receipt)."""

    body: str
    fresh_s: float
    grace_s: float


class WorldBackend(Protocol):
    @property
    def origin_timeout_s(self) -> float:
        """An attempt stops being useful when this many seconds have elapsed."""
        ...

    def now(self) -> float:
        """Monotonic virtual time in seconds."""
        ...

    def start_origin_fetch(self, key: str) -> str:
        """Start an asynchronous fetch; return a unique attempt ID."""
        ...

    def cancel_origin_fetch(self, fetch_id: str) -> None:
        """Best effort; an already queued callback can still arrive."""
        ...

    def reply_client(self, request_id: str, body: str | None) -> None:
        """Send the body verbatim, or None for a temporary failure."""
        ...


class EdgeCache(Protocol):
    def __init__(self, world: WorldBackend) -> None: ...

    def on_client_request(self, request_id: str, key: str) -> None: ...

    def on_origin_result(self, fetch_id: str, response: OriginResponse | None) -> None:
        """None reports a transient origin failure, including a reported timeout."""
        ...

    def on_purge(self, key: str) -> None: ...

    def on_clock_tick(self, now_s: float) -> None: ...
