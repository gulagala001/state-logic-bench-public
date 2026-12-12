"""External inputs, physical download operations, and the contestant entry point."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class UserCommand:
    """One enqueue, pause, resume, or cancel, identified by cmd_id across deliveries."""

    time_s: float
    cmd_id: str
    kind: str
    download_id: str
    total_bytes: int = 0
    priority: str = "normal"
    resumable: bool = True


@dataclass(frozen=True)
class TransferEvent:
    """Physical chunk, completed, or error report; offset is the chunk's starting byte."""

    time_s: float
    stream_id: str
    kind: str
    bytes_received: int = 0
    offset: int = 0
    error: str | None = None
    permanent: bool = False


@dataclass(frozen=True)
class EnvironmentEvent:
    """A disk_space_changed or network_changed notification with the new reading."""

    time_s: float
    kind: str
    available_disk_bytes: int | None = None
    network_online: bool | None = None


class WorldBackend(Protocol):
    @property
    def max_concurrent_streams(self) -> int: ...

    @property
    def available_disk_bytes(self) -> int:
        """Current scratch-space budget, inclusive of partial bytes already on disk."""
        ...

    def now(self) -> float:
        """Monotonic simulation time in seconds."""
        ...

    def start_stream(self, download_id: str, offset: int) -> str:
        """Start a transfer at a byte offset and return a fresh physical stream ID."""
        ...

    def stop_stream(self, stream_id: str) -> None:
        """Release a slot; an already in-flight report may still arrive."""
        ...

    def discard_partial(self, download_id: str) -> None:
        """Delete this download's temporary bytes."""
        ...

    def emit_status(
        self,
        active: Collection[str],
        paused: Collection[str],
        queued: Collection[str],
        completed: Collection[str],
        failed: Collection[str],
        cancelled: Collection[str],
        progress_bytes: Mapping[str, int],
        reserved_bytes: int,
    ) -> None:
        """Publish a user-visible snapshot of downloads and total scratch space committed."""
        ...


class DownloadManager(Protocol):
    def __init__(self, world: WorldBackend) -> None: ...

    def on_user_command(self, cmd: UserCommand) -> None: ...

    def on_transfer_event(self, event: TransferEvent) -> None: ...

    def on_environment_event(self, event: EnvironmentEvent) -> None: ...

    def on_clock_tick(self, now_s: float) -> None: ...
