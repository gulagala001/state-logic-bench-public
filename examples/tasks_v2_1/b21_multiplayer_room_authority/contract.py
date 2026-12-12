"""External inputs, client-visible room outputs, and the contestant entry point."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class PlayerEvent:
    """A join, leave, ready (toggle), start_request, turn_action, or host_kick."""

    time_s: float  # world time at delivery
    player_id: str
    kind: str
    action_id: str | None = None  # room-wide client request ID for a turn_action
    turn_number: int | None = None  # turn shown by the client when it sent the action
    target_player_id: str | None = None  # recipient of a host_kick


@dataclass(frozen=True)
class ConnectionEvent:
    """A transport disconnect or reconnect for a player identity."""

    time_s: float
    player_id: str
    kind: str


class WorldBackend(Protocol):
    def now(self) -> float:
        """Monotonic simulation time in seconds."""
        ...

    def emit_room_state(
        self, players: tuple[str, ...], host_id: str | None, phase: str,
        active_turn_player: str | None, turn_number: int | None,
        accepted_actions: tuple[str, ...], winner: str | None = None,
    ) -> None:
        """Publish seated player IDs and the latest match's applied action IDs, in order."""
        ...

    def notify_player(
        self, player_id: str, kind: str, text: str, facts: dict[str, Any] | None = None,
    ) -> None: ...


class MultiplayerRoomController(Protocol):
    def __init__(self, world: WorldBackend) -> None: ...

    def on_player_event(self, event: PlayerEvent) -> None: ...

    def on_connection_event(self, event: ConnectionEvent) -> None: ...

    def on_clock_tick(self, now_s: float) -> None: ...
