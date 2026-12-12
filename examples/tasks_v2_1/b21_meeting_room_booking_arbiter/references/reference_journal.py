"""Journal committed decisions, then reconcile from their projected facts.

The log is append-only, including rejections. Checkpoints only bound replay
work; they never decide a command or re-emit an effect. The whole room board
can be projected from an empty view and the journal alone.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from itertools import chain
from math import isfinite

from contract import (
    BookingAction,
    BookingChange,
    BookingRequest,
    MaintenanceEnd,
    MaintenanceWindow,
    WorldBackend,
)


_GRACE_S = 660.0
_CHECKPOINT_EVERY = 64


@dataclass(frozen=True)
class _Slot:
    room: str
    start_s: float
    end_s: float

    def valid_from(self, now_s: float) -> bool:
        return (
            isfinite(self.start_s)
            and isfinite(self.end_s)
            and now_s <= self.start_s < self.end_s
        )

    @property
    def check_in_through(self) -> float:
        return self.start_s + _GRACE_S

    def overlaps(self, other: _Slot) -> bool:
        return (
            self.room == other.room
            and self.start_s < other.end_s
            and other.start_s < self.end_s
        )


@dataclass(frozen=True)
class _Reservation:
    booking_id: str
    organizer: str
    slot: _Slot
    checked_in: bool = False


@dataclass(frozen=True)
class _Release:
    booking_id: str
    notice: str | None = None


_WindowKey = tuple[str, str]


@dataclass(frozen=True)
class _Outage:
    key: _WindowKey
    slot: _Slot


@dataclass(frozen=True)
class _Reopen:
    key: _WindowKey


@dataclass(frozen=True)
class _Advance:
    now_s: float


_Fact = _Reservation | _Release | _Outage | _Reopen | _Advance
_Receipt = tuple[str, bool, str]


@dataclass(frozen=True)
class _Commit:
    receipt: _Receipt | None
    facts: tuple[_Fact, ...]


@dataclass(frozen=True)
class _View:
    now_s: float
    reservations: dict[str, _Reservation]
    outages: dict[_WindowKey, _Slot]

    def free(self, slot: _Slot, except_id: str | None = None) -> bool:
        return not any(slot.overlaps(window) for window in self.outages.values()) and not any(
            booking_id != except_id and slot.overlaps(booking.slot)
            for booking_id, booking in self.reservations.items()
        )

    def snapshot(self) -> dict:
        return {
            booking_id: {
                "room": booking.slot.room,
                "organizer": booking.organizer,
                "start_s": booking.slot.start_s,
                "end_s": booking.slot.end_s,
                "checked_in": booking.checked_in,
            }
            for booking_id, booking in self.reservations.items()
        }


def _project(base: _View, facts: Iterable[_Fact]) -> _View:
    """Fold into copy-on-write maps; neither the base nor the facts are changed."""
    now_s, reservations, outages = base.now_s, base.reservations, base.outages
    for fact in facts:
        if isinstance(fact, (_Reservation, _Release)):
            if reservations is base.reservations:
                reservations = reservations.copy()
            if isinstance(fact, _Reservation):
                reservations[fact.booking_id] = fact
            else:
                del reservations[fact.booking_id]
        elif isinstance(fact, (_Outage, _Reopen)):
            if outages is base.outages:
                outages = outages.copy()
            if isinstance(fact, _Outage):
                outages[fact.key] = fact.slot
            else:
                del outages[fact.key]
        else:
            now_s = fact.now_s
    return _View(now_s, reservations, outages)


def _reconcile(view: _View, now_s: float) -> tuple[_Fact, ...]:
    facts: list[_Fact] = [_Advance(now_s)]
    for booking_id, booking in view.reservations.items():
        if booking.slot.end_s <= now_s:
            # A tick that jumps all the way to the end simply closes the slot.
            facts.append(_Release(booking_id))
        elif not booking.checked_in and now_s > booking.slot.check_in_through:
            facts.append(_Release(booking_id, "Reservation released: no check-in."))
    for key, window in view.outages.items():
        if window.end_s <= now_s:
            facts.append(_Reopen(key))
    return tuple(facts)


class MeetingRoomBookingArbiter:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world
        self._journal: list[_Commit] = []
        self._receipted: set[str] = set()  # Index of committed receipt IDs only.
        self._checkpoint = (0, _View(0.0, {}, {}))

    def _view(self) -> _View:
        offset, base = self._checkpoint
        tail_facts = chain.from_iterable(entry.facts for entry in self._journal[offset:])
        return _project(base, tail_facts)

    def _commit(self, before: _View, entry: _Commit) -> None:
        after = _project(before, entry.facts)
        self._journal.append(entry)
        if entry.receipt is not None:
            self._receipted.add(entry.receipt[0])
        if len(self._journal) - self._checkpoint[0] >= _CHECKPOINT_EVERY:
            self._checkpoint = (len(self._journal), after)

        # Only the new commit may drive the world, not a replay of its facts.
        if before.reservations != after.reservations:
            self.world.emit_room_schedule(after.snapshot())
        if entry.receipt is not None:
            self.world.reply_request(*entry.receipt)
        for fact in entry.facts:
            if isinstance(fact, _Release) and fact.notice is not None:
                booking = before.reservations[fact.booking_id]
                self.world.notify_organizer(booking.organizer, booking.booking_id, fact.notice)

    def _reply(
        self, view: _View, delivery_id: str, accepted: bool, message: str, *facts: _Fact
    ) -> None:
        self._commit(view, _Commit((delivery_id, accepted, message), facts))

    def on_booking_request(self, request: BookingRequest) -> None:
        if request.request_id in self._receipted:
            return
        view = self._view()
        slot = _Slot(request.room, request.start_s, request.end_s)
        if not slot.valid_from(view.now_s) or not view.free(slot):
            self._reply(view, request.request_id, False, "Slot is invalid or unavailable.")
        else:
            booking = _Reservation(request.request_id, request.organizer, slot)
            self._reply(view, request.request_id, True, "Room reserved.", booking)

    def on_check_in(self, action: BookingAction) -> None:
        if action.action_id in self._receipted:
            return
        view = self._view()
        booking = view.reservations.get(action.booking_id)
        if booking is None or booking.organizer != action.organizer:
            self._reply(view, action.action_id, False, "No live reservation for this organizer.")
        elif not booking.slot.start_s <= view.now_s <= booking.slot.check_in_through:
            self._reply(view, action.action_id, False, "Outside the check-in window.")
        else:
            confirmed = replace(booking, checked_in=True)
            self._reply(view, action.action_id, True, "Checked in.", confirmed)

    def on_cancel(self, action: BookingAction) -> None:
        if action.action_id in self._receipted:
            return
        view = self._view()
        booking = view.reservations.get(action.booking_id)
        if booking is None or booking.organizer != action.organizer:
            self._reply(view, action.action_id, False, "No live reservation for this organizer.")
        else:
            release = _Release(booking.booking_id)
            self._reply(view, action.action_id, True, "Reservation canceled.", release)

    def on_change(self, change: BookingChange) -> None:
        if change.action_id in self._receipted:
            return
        view = self._view()
        booking = view.reservations.get(change.booking_id)
        if booking is None or booking.organizer != change.organizer:
            self._reply(view, change.action_id, False, "No live reservation for this organizer.")
            return

        slot = _Slot(change.room, change.start_s, change.end_s)
        old = booking.slot
        if old.start_s <= view.now_s:
            valid = (
                booking.checked_in
                and slot.room == old.room
                and slot.start_s == old.start_s
                and isfinite(slot.end_s)
                and slot.end_s >= old.end_s
            )
        else:
            valid = slot.valid_from(view.now_s)
        if not valid or not view.free(slot, except_id=booking.booking_id):
            self._reply(view, change.action_id, False, "Cannot place the requested edit.")
        else:
            revision = replace(booking, slot=slot)
            self._reply(view, change.action_id, True, "Reservation updated.", revision)

    def on_maintenance_start(self, window: MaintenanceWindow) -> None:
        if window.action_id in self._receipted:
            return
        view = self._view()
        key = (window.room, window.window_id)
        slot = _Slot(window.room, window.start_s, window.end_s)
        if not slot.valid_from(view.now_s) or key in view.outages:
            self._reply(view, window.action_id, False, "Invalid or already-live outage window.")
            return

        displaced = [b for b in view.reservations.values() if slot.overlaps(b.slot)]
        urgent = slot.start_s == view.now_s
        if not urgent and any(b.checked_in and b.slot.start_s <= view.now_s for b in displaced):
            self._reply(view, window.action_id, False, "Outage would interrupt an ongoing meeting.")
            return

        kind = "urgent" if urgent else "planned"
        notice = f"Reservation canceled for {kind} maintenance."
        releases = (_Release(b.booking_id, notice) for b in displaced)
        outage = _Outage(key, slot)
        self._reply(view, window.action_id, True, "Outage scheduled.", outage, *releases)

    def on_maintenance_end(self, end: MaintenanceEnd) -> None:
        if end.action_id in self._receipted:
            return
        view = self._view()
        key = (end.room, end.window_id)
        if key not in view.outages:
            self._reply(view, end.action_id, False, "No matching live outage in this room.")
        else:
            self._reply(view, end.action_id, True, "Outage ended.", _Reopen(key))

    def on_clock_tick(self, now_s: float) -> None:
        view = self._view()
        if isfinite(now_s) and now_s > view.now_s:
            self._commit(view, _Commit(None, _reconcile(view, now_s)))
