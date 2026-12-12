"""External incident signals, physical operations, and the contestant entry point."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class AlertSignal:
    """One monitoring delivery, identified by event_id across retries."""

    time_s: float
    event_id: str
    service: str
    fingerprint: str
    severity: str
    kind: str


@dataclass(frozen=True)
class ResponderAction:
    """One responder request against the incident key shown by the system."""

    time_s: float
    action_id: str
    incident_key: str
    responder: str
    kind: str
    snooze_seconds: float = 0.0


@dataclass(frozen=True)
class ShiftUpdate:
    """The responder now covering one tier for a service."""

    time_s: float
    service: str
    tier: str
    responder: str


class WorldBackend(Protocol):
    def now(self) -> float:
        """Monotonic simulation time in seconds."""
        ...

    def page(self, responder: str, incident_key: str, tier: str, reason: str) -> None: ...

    def emit_incident_view(self, incidents: dict[str, dict[str, Any]]) -> None:
        """Replace the dispatch dashboard's live incident snapshot."""
        ...


class IncidentRouter(Protocol):
    def __init__(self, world: WorldBackend) -> None: ...

    def on_alert(self, signal: AlertSignal) -> None: ...

    def on_responder_action(self, action: ResponderAction) -> None: ...

    def on_shift_update(self, update: ShiftUpdate) -> None: ...

    def on_clock_tick(self, now_s: float) -> None: ...
