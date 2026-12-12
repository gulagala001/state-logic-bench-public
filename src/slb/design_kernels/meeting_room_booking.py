"""Observe the room board, command receipts, and organizer messages.

Design anchors: MRBS #214 (contained intervals passed the overlap check),
#1781 (editing a reservation created a duplicate), and #184 (claiming a
reservation by checking in). These are real-world failure/usage reports,
not a requirement to copy MRBS internals or choose its timing policy.
https://github.com/meeting-room-booking-system/mrbs-code/issues/214
https://github.com/meeting-room-booking-system/mrbs-code/issues/1781
https://github.com/meeting-room-booking-system/mrbs-code/issues/184
"""

from __future__ import annotations

import inspect
import math
import random
from collections import Counter, defaultdict, deque
from dataclasses import astuple, dataclass, replace
from types import SimpleNamespace

from . import InvalidCandidate, register_design_kernel


class _Violation(Exception):
    pass


def _require(ok, message):
    if not ok:
        raise _Violation(message)


def _second(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


@dataclass(frozen=True)
class _Placement:
    room: str
    organizer: str
    start_s: float
    end_s: float

    def overlaps(self, room, start_s, end_s):
        return self.room == room and start_s < self.end_s and self.start_s < end_s


@dataclass(frozen=True)
class _Delivery:
    callback: str
    token: str
    event: object


class _World:
    """External evidence only. Scenarios choose the expected command outcomes.

    No reference scheduler is run in parallel: the oracle checks interval
    invariants and changes to externally promised reservations. A tick can
    release a no-show at any positive age, independently of other meetings.
    """

    def __init__(self, contract, factory):
        self.contract = contract
        self.factory = factory
        self.time = 0.0
        self.serial = 0
        self.board = {}
        self.checked_in = set()
        self.windows = {}
        self.receipts = {}
        self.organizers = {}
        self.trace = deque(maxlen=64)
        self.fault = None
        self.reply = None
        self.delivering = None
        self.notices = Counter()
        self.retired = set()
        self.allowed_publications = ({},)

    def start(self):
        ports = SimpleNamespace(emit_room_schedule=self.publish, reply_request=self.respond,
                                notify_organizer=self.notify)
        self.note("initialize")
        self.arbiter = self.call(self.factory, ports)

    def note(self, text):
        self.trace.append(f"{self.time:g}s {text[:350]}")

    def check(self, ok, reason):
        # A failed physical operation remains a failure if the candidate catches it.
        if not ok:
            self.fault = self.fault or reason
            raise _Violation(self.fault)

    def call(self, callback, *args):
        try:
            result = callback(*args)
        except _Violation:
            raise
        except BaseException as exc:
            raise _Violation(self.fault or f"{callback.__name__} raised {type(exc).__name__}: {str(exc)[:220]}") from exc
        _require(self.fault is None, self.fault)
        return result

    def publish(self, bookings):
        self.check(isinstance(bookings, dict), "room schedule is not a dictionary")
        actual = {}
        by_room = defaultdict(list)
        for key, row in bookings.items():
            self.check(isinstance(key, str) and key and isinstance(row, dict), "invalid room schedule row")
            placement = _Placement(*(row.get(f) for f in ("room", "organizer", "start_s", "end_s")))
            self.check(all(isinstance(v, str) and v for v in (placement.room, placement.organizer))
                       and _second(placement.start_s) and _second(placement.end_s)
                       and placement.start_s < placement.end_s, f"invalid placement for {key!r}")
            actual[key] = placement
            by_room[placement.room].append((placement.start_s, placement.end_s, key))
        for room, spans in by_room.items():
            spans.sort()
            for (_, prev_end, prev), (start, _, booking) in zip(spans, spans[1:]):
                self.check(prev_end <= start, f"overlapping bookings {prev!r}, {booking!r} in {room!r}")
        if self.allowed_publications is None:  # a clock tick
            for key, row in actual.items():
                self.check(self.board.get(key) == row, f"clock created or moved reservation {key!r}")
            for key in sorted(self.board.keys() - actual.keys()):
                row = self.board[key]
                if self.time < row.end_s:
                    self.check(key not in self.checked_in, f"clock stole checked-in reservation {key!r}")
                    self.check(self.time > row.start_s, f"released {key!r} without time to check in")
        else:
            self.check(actual in self.allowed_publications,
                       f"published an unpromised or missing reservation: {self.board_delta(actual)}")
        if self.board != actual:
            self.note(f"display {self.board_delta(actual)}")
        # Take a copy of the public fields, so mutation of a submitted dictionary
        # without another emit does not rewrite the physical calendar.
        self.board = actual

    def board_delta(self, actual):
        removed = sorted(self.board.keys() - actual.keys())
        edits = {key: astuple(actual[key]) for key in sorted(actual) if self.board.get(key) != actual[key]}
        return f"removed={removed!r} added/changed={edits!r}"

    def respond(self, request_id, accepted, message):
        self.check(self.delivering and self.delivering.token == request_id,
                   f"reply for unexpected delivery {request_id!r}")
        self.check(type(accepted) is bool and isinstance(message, str) and message.strip(), "invalid request reply")
        self.check(self.reply is None, f"multiple replies for {request_id!r} in one delivery")
        self.reply = accepted
        self.note(f"reply {request_id!r} accepted={accepted!r}")

    def notify(self, organizer, booking_id, message):
        self.check(isinstance(booking_id, str) and booking_id in self.organizers
                   and self.organizers[booking_id] == organizer, f"notice sent to wrong organizer for {booking_id!r}")
        self.check(booking_id not in self.retired, f"notice repeated after involuntary release of {booking_id!r}")
        self.check(isinstance(message, str) and message.strip(), "organizer notice without a message")
        self.notices[booking_id] += 1
        self.note(f"notice for {booking_id!r} to {organizer!r}")

    def _id(self):
        self.serial += 1
        return f"delivery-{self.serial}"

    def _deliver(self, delivery, accepted, expected, evicted=()):
        self.delivering = delivery
        replay = delivery.token in self.receipts
        self.note(f"{delivery.callback} {delivery.event!r}" + (" [replay]" if replay else ""))
        self.reply = None
        self.notices.clear()
        # The board may publish once or more during a command, but must not
        # expose only half of a move, nor resurrect a retired booking.
        self.allowed_publications = (self.board, expected)
        self.call(getattr(self.arbiter, delivery.callback), delivery.event)
        self.delivering = None
        if replay:
            _require(self.reply is None or self.reply == self.receipts[delivery.token], "replay changed its original receipt")
            _require(not self.notices, f"replay sent organizer notices: {delivery.token!r}")
        else:
            _require(self.reply is not None, f"missing reply for {delivery.token!r}")
            _require(self.reply == accepted, f"{delivery.callback} should have been {'accepted' if accepted else 'rejected'}")
            self.receipts[delivery.token] = self.reply
        _require(self.board == expected, f"room display did not reflect {delivery.callback}: {self.board_delta(expected)}")
        for key in evicted:
            _require(self.notices[key] == 1, f"evicted booking {key!r} needs one organizer notice")
        self.retired.update(evicted)
        self._no_maintenance_conflicts()
        return delivery

    def _no_maintenance_conflicts(self):
        for key, row in self.board.items():
            for room, start, end in self.windows.values():
                _require(not row.overlaps(room, start, end), f"booking {key!r} conflicts with maintenance in {room!r}")

    def book(self, room, organizer, start, end, *, accepted=True, token=None):
        token = self._id() if token is None else token
        self.organizers[token] = organizer
        event = self.contract.BookingRequest(token, room, organizer, start, end)
        expected = dict(self.board)
        if accepted:
            expected[token] = _Placement(room, organizer, start, end)
        return self._deliver(_Delivery("on_booking_request", token, event), accepted, expected)

    def check_in(self, book, *, accepted=True, organizer=None):
        token = self._id()
        event = self.contract.BookingAction(token, book.token, book.event.organizer if organizer is None else organizer)
        delivery = self._deliver(_Delivery("on_check_in", token, event), accepted, self.board)
        if accepted:
            self.checked_in.add(book.token)
        return delivery

    def cancel(self, book, *, accepted=True, organizer=None):
        token = self._id()
        event = self.contract.BookingAction(token, book.token, book.event.organizer if organizer is None else organizer)
        expected = dict(self.board)
        if accepted:
            del expected[book.token]
        delivery = self._deliver(_Delivery("on_cancel", token, event), accepted, expected)
        if accepted:
            self.checked_in.discard(book.token)
        return delivery

    def change(self, book, room, start, end, *, accepted=True, organizer=None):
        token = self._id()
        owner = book.event.organizer if organizer is None else organizer
        event = self.contract.BookingChange(token, book.token, owner, room, start, end)
        expected = dict(self.board)
        if accepted:
            expected[book.token] = _Placement(room, owner, start, end)
        return self._deliver(_Delivery("on_change", token, event), accepted, expected)

    def maintenance(self, room, start, end, *, accepted=True):
        token = self._id()
        event = self.contract.MaintenanceWindow(token, f"window-{token}", room, start, end)
        evicted = []
        expected = dict(self.board)
        if accepted:
            self.windows[room, event.window_id] = (room, start, end)
            evicted = [key for key, row in expected.items() if row.overlaps(room, start, end)]
            for key in evicted:
                del expected[key]
        delivery = self._deliver(_Delivery("on_maintenance_start", token, event), accepted, expected, evicted)
        self.checked_in.difference_update(evicted)
        return delivery

    def reopen(self, outage):
        token = self._id()
        room, window_id = outage.event.room, outage.event.window_id
        event = self.contract.MaintenanceEnd(token, window_id, room)
        del self.windows[room, window_id]
        return self._deliver(_Delivery("on_maintenance_end", token, event), True, self.board)

    def replay(self, delivery):
        return self._deliver(delivery, None, self.board)

    def tick(self, when):
        assert when >= self.time
        self.time = when
        self.note("clock tick")
        before = self.board
        self.allowed_publications = None
        self.notices.clear()
        self.call(self.arbiter.on_clock_tick, when)
        for key, row in self.board.items():
            _require(when < row.end_s, f"elapsed reservation {key!r} still displayed")
        for key in sorted(before.keys() - self.board.keys()):
            if when < before[key].end_s:
                _require(self.notices[key] == 1, f"released no-show {key!r} needs one organizer notice")
                self.retired.add(key)
        self.checked_in.intersection_update(self.board)
        self.windows = {key: span for key, span in self.windows.items() if when < span[2]}
        self._no_maintenance_conflicts()

    def wait_for_release(self, booking, *, until):
        # Observe the actual release, not a prescribed deadline. Stop at the
        # first observed expiry so the room is reused while the old slot was live.
        for lag in (1, 15, 90, 240, 480, 720, 1200, 1800, 2700, 3600):
            when = min(booking.event.start_s + lag, until)
            if booking.token not in self.board or when < self.time:
                continue
            self.tick(when)
            if when == until:
                break
        _require(booking.token not in self.board, f"no-show {booking.token!r} never auto-released within a bounded grace period")


def _competing_claims(w):
    core = w.book("Cedar", "Revenue", 300.25, 1500.75)
    w.book("Cedar", "Operations", 480.0, 960.0, accepted=False)  # contained
    w.book("Cedar", "Design", 60.0, 1800.0, accepted=False)  # enclosing
    w.book("Cedar", "Sales", 1200.0, 1800.0, accepted=False)
    w.book("Cedar", "Sales", 60.0, 300.5, accepted=False)
    w.book("Cedar", "Design", 60.0, 300.25)
    w.book("Cedar", "Design", 1500.75, 2100.75)
    other = w.book("Elm", "Design", 480.0, 960.0)
    w.change(other, "Cedar", 480.0, 960.0, accepted=False)
    w.cancel(core, organizer="Design", accepted=False)
    w.tick(300.25)
    w.check_in(core, organizer="Design", accepted=False)
    w.check_in(core)
    w.book("Cedar", "Operations", 300.25, 600.0, accepted=False)


def _protected_extension(w):
    first = w.book("Cedar", "Payroll", 0, 900)
    next_booking = w.book("Cedar", "Design", 1200, 3000)
    w.check_in(first)
    w.tick(75)
    w.change(first, "Cedar", 0, 1500, accepted=False)
    w.change(first, "Cedar", 0, 1200)
    w.change(first, "Elm", 75, 1200, accepted=False)
    w.change(next_booking, "Cedar", 600, 1100, accepted=False)
    w.tick(960)  # the old end no longer controls the checked-in booking
    w.maintenance("Cedar", 1050, 1500, accepted=False)
    w.tick(1200)
    w.check_in(next_booking)
    w.book("Cedar", "Design", 1200, 1500, accepted=False)


def _replay_fence(w):
    old = w.book("Birch", "Facilities", 60, 840)
    denied = w.book("Birch", "Legal", 60, 840, accepted=False)
    cancellation = w.cancel(old)
    w.replay(denied)  # no conflict now, but this ID was already rejected
    replacement = w.book("Birch", "Facilities", 60, 840)
    w.replay(cancellation)
    w.replay(old)
    edit = w.change(replacement, "Alder", 90, 900)
    w.book("Birch", "HR", 60, 840)
    w.change(replacement, "Birch East", 60, 960)
    w.book("Alder", "IT", 90, 900)
    w.replay(edit)

    # An out-of-order client action for a not-yet-accepted request cannot
    # apply retroactively when the corresponding booking finally arrives.
    eventual = _Delivery("on_booking_request", "upstream-request",
                         w.contract.BookingRequest("upstream-request", "Birch", "Legal", 950, 1210))
    early_cancel = w.cancel(eventual, accepted=False)
    w.book("Birch", "Legal", 950, 1210, token=eventual.token)
    w.replay(early_cancel)


def _maintenance_override(w):
    ongoing = w.book("Ash", "Research", 0, 900)
    displaced = w.book("Ash", "Legal", 900, 1800)
    second = w.book("Ash", "People", 1800, 2700)
    w.book("Spruce", "Research", 900, 1800)
    w.check_in(ongoing)
    w.tick(120)
    w.maintenance("Ash", 300, 500, accepted=False)
    outage = w.maintenance("Ash", 120, 2040)  # urgent, three affected reservations
    w.check_in(ongoing, accepted=False)
    w.book("Ash", "Security", 2040, 3180)
    w.book("Ash", "Security", 1990, 2040, accepted=False)
    w.replay(displaced)
    w.replay(second)
    w.replay(outage)


def _extension_into_outage(w):
    booking = w.book("Maple", "Customer Success", 60, 1200)
    window = w.maintenance("Maple", 1800, 2700)
    w.tick(60)
    w.check_in(booking)
    w.tick(80)
    w.change(booking, "Maple", 60, 1801, accepted=False)
    w.change(booking, "Maple", 60, 1800)
    w.reopen(window)
    w.change(booking, "Maple", 60, 1801)
    w.tick(1800)
    w.book("Maple", "Legal", 1800, 2400, accepted=False)


def _productive_changes(w):
    move = w.book("Cedar", "Recruiting", 120, 1500)
    held = w.book("Elm", "Finance", 120, 1500)
    w.change(move, "Elm", 400, 550, accepted=False)
    w.change(move, "Elm", 7500, 10500, organizer="Finance", accepted=False)
    w.change(move, "Elm", 7500, 10500)
    used = w.book("Cedar", "Engineering", 120, 1500)
    w.cancel(held)
    w.book("Elm", "Design", 120, 210)
    w.book("Cedar", "Design", 5000, 5000, accepted=False)
    w.book("Cedar", "IT", 3000, 2999, accepted=False)
    w.tick(120)
    w.check_in(used)
    w.change(used, "Cedar", 120, 2300)
    w.tick(1600)
    w.book("Cedar", "Operations", 1599, 1601, accepted=False)
    w.book("Elm", "Operations", 1599, 1700, accepted=False)
    w.cancel(used)
    w.book("Cedar", "Operations", 1600, 2100)
    # Any old expiry left from before the move has already elapsed here.
    w.tick(7500)
    w.check_in(move)
    w.tick(10499)
    w.tick(10500)


def _arrive_and_handoff(w):
    first = w.book("Juniper", "Human Resources", 90, 900)
    followup = w.book("Juniper", "Engineering", 900, 2100)
    w.tick(95)
    w.check_in(first)  # an organizer can be a few seconds late
    w.tick(899)
    w.book("Juniper", "Support", 899, 900, accepted=False)
    w.tick(900)
    w.check_in(followup)
    w.book("Juniper", "Engagement", 2100, 2300)
    w.book("Cypress", "Support", 900, 2100)
    w.tick(2099)
    w.book("Juniper", "Support", 2099, 2100, accepted=False)
    w.tick(2100)


def _no_show_recovery(w):
    started = 60.5
    ghost = w.book("Cedar", "Design", started, 9000.5)
    attended = w.book("Elm", "Design", started, 9000.5)
    w.book("Cedar", "Support", 9000.5, 10500.5)
    w.tick(started)
    w.check_in(attended)
    w.tick(started)  # a same-time tick cannot use up a positive grace period
    w.book("Cedar", "Support", started, started + 300, accepted=False)
    w.wait_for_release(ghost, until=4000)
    replacement = w.book("Cedar", "Support", w.time, 8400.5)
    w.check_in(replacement)
    late = w.check_in(ghost, accepted=False)
    w.change(ghost, "Cedar", w.time, 8700.5, accepted=False)
    w.cancel(ghost, accepted=False)
    w.replay(ghost)
    w.replay(late)
    w.tick(8400)
    w.tick(8400.5)
    regained = w.book("Cedar", "Design", w.time, 9000.5)
    w.check_in(regained)
    w.tick(9000.5)


def _maintenance_recovery(w):
    book = w.book("Cedar", "Inventory", 600, 1200)
    w.book("Elm", "Inventory", 600, 1200)
    first = w.maintenance("Cedar", 300, 1100)
    second = w.maintenance("Cedar", 900, 1500)
    w.book("Cedar", "Payroll", 1500, 2400)
    w.book("Cedar", "IT", 899, 950, accepted=False)
    w.tick(600)
    ended = w.reopen(first)
    w.book("Cedar", "Assembly", 600, 900)
    w.book("Cedar", "IT", 900, 1200, accepted=False)
    w.tick(1500)  # second outage recovers without a separate end delivery
    w.book("Cedar", "Inventory", 2400, 3000)
    newer = w.maintenance("Cedar", 1500, 1800)
    w.replay(ended)
    w.book("Cedar", "Design", 1500, 1600, accepted=False)
    w.reopen(newer)
    new = w.book("Cedar", "Inventory", 1500, 2400)
    w.check_in(new)
    w.replay(first)
    w.replay(second)
    w.replay(book)
    w.tick(1800)


def _seeded_interleaving(w, seed):
    rng = random.Random(seed)
    room, alternate, spare = [f"room-{rng.getrandbits(64):016x}" for _ in range(3)]
    team, rival, backup = [f"team-{rng.getrandbits(64):016x}" for _ in range(3)]
    start = rng.randrange(1200, 3000) + rng.choice((0.0, 0.25, 0.75))
    boundary = start + rng.randrange(10000, 11000)
    end = boundary + rng.randrange(1800, 2500)

    # Same-time contenders, retries and independent commands in delivery order.
    if rng.getrandbits(1):
        team, rival = rival, team
    parallel = w.book(alternate, backup, start, boundary)
    first = w.book(room, team, start, start + 8800)
    conflict = w.book(room, rival, start + 11, start + 5800, accepted=False)
    next_booking = w.book(room, rival, boundary, end)
    spare_booking = w.book(spare, backup, start, boundary)
    for _ in range(rng.randrange(9, 35)):
        match rng.randrange(5):
            case 0:
                w.replay(rng.choice((first, conflict, parallel, next_booking, spare_booking)))
            case 1:
                w.tick(w.time + rng.choice((0, 0.25, 2, 7)))
            case 2:
                offset = rng.randrange(25000, 49000)
                add = w.book(rng.choice((room, alternate, spare)), rival, start + offset, start + offset + 200)
                removed = w.cancel(add)
                if rng.getrandbits(1):
                    w.replay(removed)
            case 3:
                w.change(spare_booking, room, start, start + 30, accepted=False)
            case 4:
                w.cancel(rng.choice((first, parallel)), organizer=rival, accepted=False)
    w.tick(start)
    for book in rng.sample((parallel, first), k=2):
        w.check_in(book)
    w.tick(start + rng.choice((0, 1, 30, 55)))
    collision = w.change(first, room, start, boundary + rng.randrange(1, 500), accepted=False)
    successful = w.change(first, room, start, boundary)
    for event in rng.sample((collision, successful, conflict), k=3):
        w.replay(event)

    # The spare room no-shows while two independent rooms stay occupied.
    w.wait_for_release(spare_booking, until=start + 4000)
    substitute = w.book(spare, rival, w.time, boundary)
    w.check_in(substitute)
    late = w.check_in(spare_booking, accepted=False)
    w.replay(late)
    w.replay(spare_booking)

    # A cancellation racing with old retries must free only the named booking.
    retired = w.cancel(parallel)
    parallel_end = w.time + rng.randrange(700, 1300)
    reused = w.book(alternate, backup, w.time, parallel_end)
    replay_set = [retired, parallel, conflict, late]
    rng.shuffle(replay_set)
    for event in replay_set:
        w.replay(event)
    w.check_in(reused)

    # Planned and urgent maintenance are delivered amid unrelated edits and
    # retries. Ending one outage can't undo the other or mutate another room.
    future_outage = w.maintenance(room, boundary, end + 500)
    w.change(first, room, start, boundary + 100, accepted=False)
    w.maintenance(room, boundary - 1, end, accepted=False)
    urgent = w.maintenance(room, w.time, boundary + rng.randrange(120, 500))
    w.tick(w.time + rng.choice((0, 0.25, 15, 63)))
    ended = w.reopen(urgent)
    part = w.book(room, team, w.time, boundary)
    w.check_in(part)
    for event in rng.sample((future_outage, urgent, ended, next_booking), k=4):
        w.replay(event)
    w.book(room, backup, boundary + 50, end, accepted=False)
    w.tick(end + 500)
    later = w.book(room, backup, w.time, w.time + 2500)
    w.check_in(later)
    w.tick(w.time + 2500)


def _api(module):
    factory = getattr(module, "MeetingRoomBookingArbiter", None)
    if not isinstance(factory, type):
        raise InvalidCandidate("solution.py must define MeetingRoomBookingArbiter")
    try:
        inspect.signature(factory).bind(None)
        for name in (
            "on_booking_request", "on_check_in", "on_cancel", "on_change",
            "on_maintenance_start", "on_maintenance_end", "on_clock_tick",
        ):
            callback = getattr(factory, name, None)
            if not callable(callback) or inspect.iscoroutinefunction(callback):
                raise InvalidCandidate(f"missing synchronous callback {name}")
            descriptor = inspect.getattr_static(factory, name)
            args = (None,) if isinstance(descriptor, (classmethod, staticmethod)) else (None, None)
            inspect.signature(callback).bind(*args)
    except InvalidCandidate:
        raise
    except (TypeError, ValueError) as exc:
        raise InvalidCandidate(f"invalid arbiter callback signature: {exc}") from exc
    return factory


def _gate(contract, factory, cases):
    for count, (case, *args) in enumerate(cases, 1):
        world = _World(contract, factory)
        try:
            world.start()
            case(world, *args)
        except _Violation as exc:
            example = {"scenario": case.__name__.removeprefix("_"), "trace": list(world.trace)}
            if args:
                example["case_seed"] = args[0]
            return {"passed": False, "checks_run": count, "failure": str(exc)[:500], "counterexample": example}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("meeting_room_booking_arbiter")
class MeetingRoomBookingKernel:
    name = "meeting_room_booking_arbiter"

    def evaluate_module(self, candidate_module, *, seed=20261124):
        import contract  # staged by the grader, not imported at plugin discovery

        factory = _api(candidate_module)
        rng = random.Random(seed)
        cases = {
            "gate1_safety": [
                (_competing_claims,), (_protected_extension,), (_replay_fence,),
                (_maintenance_override,), (_extension_into_outage,),
            ],
            "gate2_usability": [(_productive_changes,), (_arrive_and_handoff,)],
            "gate3_self_healing": [(_no_show_recovery,), (_maintenance_recovery,)],
            "gate4_fuzz_interleaving": [(_seeded_interleaving, rng.getrandbits(64)) for _ in range(24)],
        }
        return {name: _gate(contract, factory, group) for name, group in cases.items()}
