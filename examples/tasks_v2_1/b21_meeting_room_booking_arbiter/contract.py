"""External room-calendar deliveries, display and messaging ports."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class BookingRequest:
    request_id: str
    room: str
    organizer: str
    start_s: float
    end_s: float


@dataclass(frozen=True)
class BookingAction:
    action_id: str
    booking_id: str
    organizer: str


@dataclass(frozen=True)
class BookingChange:
    """The organizer's desired room and interval, not a relative delta."""

    action_id: str
    booking_id: str
    organizer: str
    room: str
    start_s: float
    end_s: float


@dataclass(frozen=True)
class MaintenanceWindow:
    action_id: str
    window_id: str
    room: str
    start_s: float
    end_s: float


@dataclass(frozen=True)
class MaintenanceEnd:
    action_id: str
    window_id: str
    room: str


class WorldBackend(Protocol):
    def emit_room_schedule(self, bookings: dict[str, dict[str, Any]]) -> None:
        """Replace the room display with current reservations, keyed by booking ID."""
        ...

    def reply_request(self, request_id: str, accepted: bool, message: str) -> None:
        """Reply to a delivery ID (request_id or action_id)."""
        ...

    def notify_organizer(self, organizer: str, booking_id: str, message: str) -> None: ...


class MeetingRoomBookingArbiter(Protocol):
    def __init__(self, world: WorldBackend) -> None: ...

    def on_booking_request(self, request: BookingRequest) -> None: ...

    def on_check_in(self, action: BookingAction) -> None: ...

    def on_cancel(self, action: BookingAction) -> None: ...

    def on_change(self, change: BookingChange) -> None: ...

    def on_maintenance_start(self, window: MaintenanceWindow) -> None: ...

    def on_maintenance_end(self, end: MaintenanceEnd) -> None: ...

    def on_clock_tick(self, now_s: float) -> None: ...
