"""Design the booking arbiter described in prompt.md."""

from contract import BookingAction, BookingChange, BookingRequest, MaintenanceEnd, MaintenanceWindow, WorldBackend


class MeetingRoomBookingArbiter:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world

    def on_booking_request(self, request: BookingRequest) -> None:
        raise NotImplementedError

    def on_check_in(self, action: BookingAction) -> None:
        raise NotImplementedError

    def on_cancel(self, action: BookingAction) -> None:
        raise NotImplementedError

    def on_change(self, change: BookingChange) -> None:
        raise NotImplementedError

    def on_maintenance_start(self, window: MaintenanceWindow) -> None:
        raise NotImplementedError

    def on_maintenance_end(self, end: MaintenanceEnd) -> None:
        raise NotImplementedError

    def on_clock_tick(self, now_s: float) -> None:
        raise NotImplementedError
