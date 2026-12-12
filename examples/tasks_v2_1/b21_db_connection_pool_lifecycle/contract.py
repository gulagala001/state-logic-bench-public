"""Physical pool inputs, driver operations and the contestant entry point."""

from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True)
class BorrowRequest:
    request_id: str
    deadline_s: float  # Absolute monotonic time; no grant at or after this time.


@dataclass(frozen=True)
class ReturnConnection:
    request_id: str  # The request ID that received the grant identifies the lease.
    connection_id: str
    condition: Literal["clean", "dirty", "broken"]


@dataclass(frozen=True)
class CancelWaiter:
    request_id: str


@dataclass(frozen=True)
class BackendResult:
    operation_id: str
    kind: Literal["connect", "reset", "ping"]
    ok: bool
    connection_id: str | None = None  # Absent on failed connect only.


class WorldBackend(Protocol):
    @property
    def max_connections(self) -> int:
        """Limit on live physical connections plus unresolved opens."""
        ...

    def now(self) -> float:
        """Current monotonic time in seconds."""
        ...

    def open_connection(self) -> str:
        """Start an async connect; return a unique operation ID, not a socket ID."""
        ...

    def reset_connection(self, connection_id: str, *, validate_only: bool = False) -> str:
        """Start reset plus health check (reset result), or just a health check (ping result).

        Return a unique operation ID. A failed reset or ping leaves a socket to close.
        """
        ...

    def close_connection(self, connection_id: str) -> None:
        """Close a physical socket; an outstanding reset/ping may still report back."""
        ...

    def grant_borrow(self, request_id: str, connection_id: str) -> None:
        """Deliver the exclusive lease to a still-waiting caller."""
        ...

    def reject_borrow(self, request_id: str, reason: Literal["cancelled", "timeout", "draining"]) -> None:
        """Resolve a request without lending it a connection."""
        ...


class ConnectionPool(Protocol):
    def __init__(self, world: WorldBackend) -> None: ...

    def on_borrow(self, request: BorrowRequest) -> None: ...

    def on_return(self, returned: ReturnConnection) -> None: ...

    def on_cancel(self, cancelled: CancelWaiter) -> None: ...

    def on_backend_result(self, result: BackendResult) -> None: ...

    def on_drain(self) -> None: ...

    def on_clock_tick(self, now_s: float) -> None: ...
