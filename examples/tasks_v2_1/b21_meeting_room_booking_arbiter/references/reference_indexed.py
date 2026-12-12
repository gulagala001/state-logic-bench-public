"""Room-local calendars with a shared deadline queue.

The booking ID is stable; each replacement record is a new revision. A timer
can release only the exact record for which it was scheduled.
"""

from bisect import bisect_left
from dataclasses import dataclass, replace
from heapq import heapify, heappop, heappush
from itertools import count
from math import inf, isfinite, nextafter
from operator import attrgetter

from contract import (
    BookingAction,
    BookingChange,
    BookingRequest,
    MaintenanceEnd,
    MaintenanceWindow,
    WorldBackend,
)


_GRACE_S = 240.0
_START = attrgetter("start_s")


@dataclass(frozen=True, slots=True)
class _Booking:
    booking_id: str
    room: str
    organizer: str
    start_s: float
    end_s: float
    checked_in: bool = False


@dataclass(frozen=True, slots=True)
class _Window:
    window_id: str
    room: str
    start_s: float
    end_s: float


class MeetingRoomBookingArbiter:
    def __init__(self, world: WorldBackend) -> None:
        self._world = world
        self._now = 0.0
        self._seen: set[str] = set()
        self._bookings: dict[str, _Booking] = {}
        self._calendar: dict[str, list[_Booking]] = {}
        self._windows: dict[str, dict[str, _Window]] = {}
        self._window_count = 0
        self._deadlines: list[tuple[float, int, _Booking | _Window]] = []
        self._serial = count()

    def _claim(self, delivery_id: str) -> bool:
        if delivery_id in self._seen:
            return False
        self._seen.add(delivery_id)
        return True

    def _publish(self) -> None:
        self._world.emit_room_schedule({
            booking_id: {
                "room": booking.room,
                "organizer": booking.organizer,
                "start_s": booking.start_s,
                "end_s": booking.end_s,
            }
            for booking_id, booking in self._bookings.items()
        })

    def _reply(self, delivery_id: str, accepted: bool, message: str, *, changed=False) -> None:
        self._compact_timers()
        if changed:
            self._publish()
        self._world.reply_request(delivery_id, accepted, message)

    def _owned(self, booking_id: str, organizer: str) -> _Booking | None:
        booking = self._bookings.get(booking_id)
        return booking if booking is not None and booking.organizer == organizer else None

    def _new_interval(self, start_s: float, end_s: float) -> bool:
        return isfinite(start_s) and isfinite(end_s) and self._now <= start_s < end_s

    def _overlapping_bookings(self, room: str, start_s: float, end_s: float):
        calendar = self._calendar.get(room, ())
        index = bisect_left(calendar, start_s, key=_START)
        # Disjoint reservations mean only the immediate predecessor can
        # overlap from the left. Then walk forward only through the window.
        if index and calendar[index - 1].end_s > start_s:
            index -= 1
        while index < len(calendar) and calendar[index].start_s < end_s:
            yield calendar[index]
            index += 1

    def _available(
        self, room: str, start_s: float, end_s: float, *, ignore: _Booking | None = None
    ) -> bool:
        return not any(
            booking is not ignore for booking in self._overlapping_bookings(room, start_s, end_s)
        ) and not any(
            start_s < window.end_s and window.start_s < end_s
            for window in self._windows.get(room, {}).values()
        )

    def _arm(self, deadline: float, record: _Booking | _Window) -> None:
        heappush(self._deadlines, (deadline, next(self._serial), record))

    def _is_current(self, record: _Booking | _Window) -> bool:
        if isinstance(record, _Booking):
            return self._bookings.get(record.booking_id) is record
        return self._windows.get(record.room, {}).get(record.window_id) is record

    def _compact_timers(self) -> None:
        live = len(self._bookings) + self._window_count
        if len(self._deadlines) > 2 * live + 64:
            self._deadlines = [timer for timer in self._deadlines if self._is_current(timer[2])]
            heapify(self._deadlines)

    def _install_booking(self, booking: _Booking) -> None:
        calendar = self._calendar.setdefault(booking.room, [])
        index = bisect_left(calendar, booking.start_s, key=_START)
        calendar.insert(index, booking)
        self._bookings[booking.booking_id] = booking
        deadline = booking.end_s
        if not booking.checked_in:
            # Grace includes its exact endpoint. The slot is released at the
            # first representable time after that endpoint, or at natural end.
            deadline = min(deadline, nextafter(booking.start_s + _GRACE_S, inf))
        self._arm(deadline, booking)

    def _remove_booking(self, booking: _Booking) -> None:
        del self._bookings[booking.booking_id]
        calendar = self._calendar[booking.room]
        calendar.pop(bisect_left(calendar, booking.start_s, key=_START))
        if not calendar:
            del self._calendar[booking.room]

    def _remove_window(self, window: _Window) -> None:
        windows = self._windows[window.room]
        del windows[window.window_id]
        self._window_count -= 1
        if not windows:
            del self._windows[window.room]

    def on_booking_request(self, request: BookingRequest) -> None:
        if not self._claim(request.request_id):
            return
        if not self._new_interval(request.start_s, request.end_s):
            self._reply(request.request_id, False, "Choose a valid interval starting now or later.")
        elif not self._available(request.room, request.start_s, request.end_s):
            self._reply(request.request_id, False, "The requested slot is unavailable.")
        else:
            self._install_booking(_Booking(
                request.request_id, request.room, request.organizer, request.start_s, request.end_s
            ))
            self._reply(request.request_id, True, "Room booked.", changed=True)

    def on_check_in(self, action: BookingAction) -> None:
        if not self._claim(action.action_id):
            return
        booking = self._owned(action.booking_id, action.organizer)
        if booking is None:
            self._reply(action.action_id, False, "No live booking of yours matches that ID.")
        elif self._now < booking.start_s:
            self._reply(action.action_id, False, "Check-in opens when the meeting starts.")
        else:
            if not booking.checked_in:
                self._remove_booking(booking)
                self._install_booking(replace(booking, checked_in=True))
            self._reply(action.action_id, True, "Checked in.")

    def on_cancel(self, action: BookingAction) -> None:
        if not self._claim(action.action_id):
            return
        booking = self._owned(action.booking_id, action.organizer)
        if booking is None:
            self._reply(action.action_id, False, "No live booking of yours matches that ID.")
        else:
            self._remove_booking(booking)
            self._reply(action.action_id, True, "Reservation canceled.", changed=True)

    def on_change(self, change: BookingChange) -> None:
        if not self._claim(change.action_id):
            return
        booking = self._owned(change.booking_id, change.organizer)
        if booking is None:
            self._reply(change.action_id, False, "No live booking of yours matches that ID.")
            return
        room, start, end = change.room, change.start_s, change.end_s
        if (room, start, end) == (booking.room, booking.start_s, booking.end_s):
            self._reply(change.action_id, True, "Reservation unchanged.")
            return
        if booking.start_s <= self._now:
            valid = (
                booking.checked_in and room == booking.room and start == booking.start_s
                and isfinite(end) and end > booking.end_s
            )
        else:
            valid = self._new_interval(start, end)
        if not valid:
            self._reply(change.action_id, False, "That change is not allowed for this reservation.")
        elif not self._available(room, start, end, ignore=booking):
            self._reply(change.action_id, False, "The new slot is unavailable; the original remains booked.")
        else:
            self._remove_booking(booking)
            self._install_booking(replace(booking, room=room, start_s=start, end_s=end))
            self._reply(change.action_id, True, "Reservation updated.", changed=True)

    def on_maintenance_start(self, window: MaintenanceWindow) -> None:
        if not self._claim(window.action_id):
            return
        if not self._new_interval(window.start_s, window.end_s):
            self._reply(window.action_id, False, "Choose a valid outage starting now or later.")
            return
        if window.window_id in self._windows.get(window.room, {}):
            self._reply(window.action_id, False, "That maintenance window is already on the calendar.")
            return
        affected = list(self._overlapping_bookings(window.room, window.start_s, window.end_s))
        if window.start_s > self._now and any(
            booking.checked_in and booking.start_s <= self._now for booking in affected
        ):
            self._reply(window.action_id, False, "Planned maintenance would interrupt a meeting underway.")
            return
        record = _Window(window.window_id, window.room, window.start_s, window.end_s)
        self._windows.setdefault(record.room, {})[record.window_id] = record
        self._window_count += 1
        self._arm(record.end_s, record)
        for booking in affected:
            self._remove_booking(booking)
        self._reply(window.action_id, True, "Maintenance scheduled.", changed=bool(affected))
        for booking in affected:
            self._world.notify_organizer(
                booking.organizer, booking.booking_id, "Reservation canceled due to room maintenance."
            )

    def on_maintenance_end(self, end: MaintenanceEnd) -> None:
        if not self._claim(end.action_id):
            return
        window = self._windows.get(end.room, {}).get(end.window_id)
        if window is None:
            self._reply(end.action_id, False, "No matching maintenance window remains.")
        else:
            self._remove_window(window)
            self._reply(end.action_id, True, "Maintenance window ended.")

    def on_clock_tick(self, now_s: float) -> None:
        self._now = now_s
        changed = False
        no_shows = []
        while self._deadlines and self._deadlines[0][0] <= now_s:
            _, _, record = heappop(self._deadlines)
            if not self._is_current(record):
                continue
            if isinstance(record, _Window):
                self._remove_window(record)
            else:
                self._remove_booking(record)
                changed = True
                if now_s < record.end_s:
                    no_shows.append(record)
        self._compact_timers()
        if changed:
            self._publish()
        for booking in no_shows:
            self._world.notify_organizer(
                booking.organizer, booking.booking_id, "Reservation released after missed check-in."
            )
