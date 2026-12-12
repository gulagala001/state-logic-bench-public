"""Observe the calendar only through the same per-device TCP protocol as the starter."""

from __future__ import annotations

import secrets
import socket
import time
from datetime import date, timedelta
from functools import partial

from slb.program_services import register_program_service
from slb.program_services._v3_helpers import barrier_wave, pick_free_port, with_sigstop_pause
from slb.v2.track_c_program import CandidateProgramError, CandidateStartupError, ProgramServiceContext

Row = tuple[str, str, str]
View = tuple[int, list[Row]]
WINDOW = ("1990-01-01", "2200-01-01")


def _check(ok: bool, message: str) -> None:
    if not ok:
        raise CandidateProgramError(message)


def _id() -> str:
    return "team-" + secrets.token_hex(6)


def _days(first: str, count: int, step: int = 1) -> list[str]:
    start = date.fromisoformat(first)
    return [(start + timedelta(days=i * step)).isoformat() for i in range(count)]


def _encoded(*fields: object) -> bytes:
    return ("\t".join(map(str, fields)) + "\n").encode()


class _Editor:
    def __init__(self, ctx: ProgramServiceContext):
        self.ctx = ctx
        self.dir = ctx.workdir / _id()
        self.dir.mkdir()
        self.binary = ctx.build_rust_binary("calendar")
        self.start()

    def start(self) -> None:
        self.addr = ("127.0.0.1", pick_free_port())
        self.proc = self.ctx.spawn([str(self.binary), "--port", str(self.addr[1]), "--data-dir", str(self.dir)])
        until = min(self.ctx.deadline, time.monotonic() + 12)
        while time.monotonic() < until:
            code = self.proc.poll()
            if code is not None:
                raise CandidateStartupError(f"calendar exited before PING, status={code}")
            try:
                if self.call("PING") == (0, []):
                    return
            except CandidateProgramError:
                pass
            time.sleep(0.05)
        raise CandidateStartupError("calendar did not answer PING")

    def restart(self) -> None:
        _check(self.ctx.sigkill(self.proc), "no live calendar process to kill")
        self.ctx.details["sigkills"] = self.ctx.details.get("sigkills", 0) + 1
        self.start()

    def connect(self) -> socket.socket:
        try:
            return socket.create_connection(self.addr, timeout=min(self.ctx.remaining(), 8))
        except OSError as exc:
            raise CandidateProgramError(f"calendar not accepting connections: {exc}") from exc

    def call(self, op: str, *args: object) -> View | None:
        try:
            with self.connect() as sock, sock.makefile("rb") as stream:
                sock.sendall(_encoded(op, *args))
                lines = []
                while True:
                    raw = stream.readline(65537)
                    _check(raw.endswith(b"\n") and len(lines) <= 1025, f"{op}: incomplete or oversized reply")
                    if raw == b".\n":
                        break
                    lines.append(raw[:-1].decode().split("\t"))
        except (OSError, UnicodeError) as exc:
            raise CandidateProgramError(f"{op}: unreadable reply: {exc}") from exc
        _check(bool(lines), f"{op}: missing status")
        if lines[0][0] == "ERR":
            _check(len(lines) == 1, f"{op}: unexpected rows with rejection")
            return None
        header = lines[0]
        _check(len(header) == 2 and header[0] == "OK" and header[1].isascii()
               and header[1].isdigit() and len(header[1]) <= 20, f"{op}: invalid revision")
        _check(op == "VIEW" or len(lines) == 1, f"{op}: unexpected rows")
        _check(all(len(row) == 3 for row in lines[1:]), f"{op}: invalid occurrence")
        return int(header[1]), sorted((key, day, title) for key, day, title in lines[1:])

    def accept(self, revision: int, op: str, *args: object) -> None:
        result = self.call(op, *args)
        _check(result == (revision, []), f"{op}: expected revision {revision}, got {result!r}")

    def reject(self, op: str, *args: object) -> None:
        _check(self.call(op, *args) is None, f"{op}: accepted an invalid or overlapping change")

    def view(self, uid: str, revision: int, rows: list[Row], window: tuple[str, str] = WINDOW) -> None:
        result = self.call("VIEW", uid, *window)
        _check(result is not None and result[0] == revision, f"VIEW: lost series or wrong revision {revision}")
        expected = sorted(row for row in rows if window[0] <= row[1] < window[1])
        if result[1] != expected:
            raise CandidateProgramError(
                f"VIEW: wrong instances at revision {revision}, expected {expected[:8]!r}, got {result[1][:8]!r}"
            )


class RecurringCalendar:
    name = "v31_rs_recurring_calendar"
    profile_revisions = {"functional": 2, "concurrent": 2}
    max_in_flight = 8
    crash_scenarios = ("exception_overlay", "offline_fences", "interrupted_split")

    def functional(self, ctx: ProgramServiceContext) -> None:
        cal = _Editor(ctx)
        uid = _id()
        # The missing days are not slots. The month following a short month
        # still uses the original day rather than a clamped anniversary.
        dates = ["2027-12-31", "2028-01-31", "2028-03-31", "2028-05-31", "2028-07-31", "2028-08-31"]
        title = "预算 年度 " + secrets.token_hex(3)
        rows = [(d, d, title) for d in dates]
        cal.accept(1, "CREATE", uid, dates[0], "MONTHLY", len(dates), title)
        cal.view(uid, 1, rows)
        cal.reject("CREATE", uid, dates[1], "DAILY", 2, "unrelated")
        cal.reject("CANCEL", uid, 1, "2028-02-29")
        cal.reject("ONE", uid, 1, dates[1], "2028-02-30", "invalid")
        cal.reject("RESET", uid, 2, dates[-1])
        cal.reject("CANCEL", uid, 0, dates[0])
        cal.view(uid, 1, rows)
        ctx.checkpoint("calendar_identity_and_count")

        # A prior slot moves into a different month; a later one crosses
        # backwards. Range edits still use the ORIGINAL slot order.
        cal.accept(2, "ONE", uid, 1, dates[0], dates[3], "review")
        rows[0] = (dates[0], dates[3], "review")
        cal.view(uid, 2, rows, (dates[3], "2028-06-01"))
        cal.accept(3, "ONE", uid, 2, dates[4], "2028-02-29", "leap")
        rows[4] = (dates[4], "2028-02-29", "leap")
        cal.view(uid, 3, rows, ("2028-02-29", dates[2]))
        cal.accept(4, "CANCEL", uid, 3, dates[3])
        cal.accept(5, "FUTURE", uid, 4, dates[2], "2028-04-02", "Pacific")
        rows[2] = (dates[2], "2028-04-02", "Pacific")
        rows[5] = (dates[5], "2028-09-02", "Pacific")
        cal.view(uid, 5, rows[:3] + rows[4:])
        cal.reject("RESET", uid, 5, "2028-04-02")
        ctx.checkpoint("moved_instances_and_windows")

        cal.accept(6, "FUTURE", uid, 5, dates[3], "2028-05-30", "West")
        rows[5] = (dates[5], "2028-08-30", "West")
        cal.view(uid, 6, rows[:3] + rows[4:])
        cal.accept(7, "RESET", uid, 6, dates[3])
        rows[3] = (dates[3], "2028-05-30", "West")
        cal.view(uid, 7, rows)
        cal.accept(8, "FUTURE", uid, 7, dates[1], "2028-02-01", "East")
        for index, actual in [(1, "2028-02-01"), (2, "2028-04-01"), (3, "2028-06-01"), (5, "2028-09-01")]:
            rows[index] = (dates[index], actual, "East")
        cal.view(uid, 8, rows)
        cal.accept(9, "RESET", uid, 8, dates[4])
        rows[4] = (dates[4], "2028-08-01", "East")
        cal.view(uid, 9, rows)
        # Replacing an override is not a stack: RESET should not resurface
        # the cancellation or earlier appointment which preceded it.
        cal.accept(10, "CANCEL", uid, 9, dates[0])
        cal.view(uid, 10, rows[1:])
        cal.accept(11, "ONE", uid, 10, dates[0], dates[0], "rescheduled")
        cal.view(uid, 11, [(dates[0], dates[0], "rescheduled"), *rows[1:]])
        cal.accept(12, "RESET", uid, 11, dates[0])
        cal.view(uid, 12, [(dates[0], dates[0], title), *rows[1:]])
        ctx.checkpoint("nested_plans_and_reset")

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        cal = _Editor(ctx)
        uid, other = _id(), _id()
        dates = _days("2028-02-01", self.max_in_flight, 7)
        cal.accept(1, "CREATE", uid, dates[0], "WEEKLY", len(dates), "first")
        # Devices offline at v1, editing distinct original slots. None need
        # conflict even though all participants now meet on the same day.
        rows = [(d, "2028-02-29", f"team {i}") for i, d in enumerate(dates)]
        replies = barrier_wave(ctx, [partial(cal.call, "ONE", uid, 1, *row) for row in rows])
        _check(sorted(r[0] for r in replies if r) == list(range(2, 10)),
               "lost a disjoint offline edit or issued duplicate revisions")
        cal.view(uid, 9, rows)
        ctx.checkpoint("merge_nonoverlap")

        # Identical conflict footprint. The acknowledged winner must own both
        # the version and the resulting value, not merely one of the two.
        names = [_id() for _ in dates]
        replies = barrier_wave(ctx, [partial(cal.call, "ONE", uid, 9, dates[2], dates[3], name) for name in names])
        _check([r for r in replies if r] == [(10, [])], "same-slot race did not elect one winner")
        rows[2] = (dates[2], dates[3], names[replies.index((10, []))])
        cal.view(uid, 10, rows)
        cal.accept(11, "CANCEL", uid, 10, dates[-1])
        cal.accept(12, "RESET", uid, 11, dates[-1])
        rows[-1] = (dates[-1], dates[-1], "first")
        cal.reject("FUTURE", uid, 10, dates[3], dates[1], "stale")
        cal.view(uid, 12, rows)
        ctx.checkpoint("overlap_and_undo")

        # Leave one user typing. Concurrent reads may observe either whole
        # calendar image, not a mixed set of dates or a mismatched revision.
        days = _days("2028-02-25", 64)
        old = [(day, day, "shift") for day in days]
        new = [(day, shifted, "after") for day, shifted in zip(days, _days("2028-02-28", len(days)))]
        cal.accept(1, "CREATE", other, days[0], "DAILY", len(days), "shift")
        with cal.connect() as slow:
            try:
                slow.sendall(_encoded("ONE", uid, 12, dates[0], dates[-1], "unfinished")[:-1])
            except OSError as exc:
                raise CandidateProgramError(f"could not open unfinished edit: {exc}") from exc
            actions = [partial(cal.call, "VIEW", other, *WINDOW)] * 7
            actions.insert(3, partial(cal.call, "FUTURE", other, 1, days[0], "2028-02-28", "after"))
            replies = barrier_wave(ctx, actions)
            _check(replies.pop(3) == (2, []), "independent calendar update blocked")
            _check(all(r in ((1, old), (2, new)) for r in replies), "VIEW mixed two plan revisions")
        cal.view(other, 2, new)
        cal.view(uid, 12, rows)
        # A stale suffix can also be safe: the only intervening edit was
        # before its boundary, even though that meeting moved into the suffix.
        cal.accept(3, "ONE", other, 2, days[0], days[7], "offsite")
        cal.accept(4, "FUTURE", other, 2, days[1], days[1], "restored")
        cal.view(other, 4, [(days[0], days[7], "offsite")] + [(d, d, "restored") for d in days[1:]])
        ctx.checkpoint("independent_progress_and_atomic_view")

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        cal = _Editor(ctx)
        uid = _id()
        days = _days("2028-12-24", 7)
        cal.accept(1, "CREATE", uid, days[0], "DAILY", len(days), "original")
        cal.accept(2, "CANCEL", uid, 1, days[3])
        cal.accept(3, "ONE", uid, 2, days[5], days[0], "moved")
        cal.accept(4, "FUTURE", uid, 3, days[2], "2029-01-02", "delayed")
        rows = [(d, d, "original") for d in days[:2]]
        rows += [(d, actual, "delayed") for d, actual in zip(days[2:], _days("2029-01-02", 5))]
        rows[5] = (days[5], days[0], "moved")
        cal.restart()
        cal.view(uid, 4, rows[:3] + rows[4:])
        cal.accept(5, "RESET", uid, 4, days[3])
        cal.view(uid, 5, rows)
        ctx.checkpoint(self.crash_scenarios[0])

        cal.restart()
        cal.reject("ONE", uid, 3, days[5], days[2], "old device")
        cal.reject("FUTURE", uid, 4, days[2], days[2], "undo the reset")
        cal.accept(6, "ONE", uid, 1, days[0], days[1], "offline")
        rows[0] = (days[0], days[1], "offline")
        cal.view(uid, 6, rows)
        ctx.checkpoint(self.crash_scenarios[1])

        # Batch a request while paused, resume, and kill without reading
        # the response. Neither a specific commit point nor disk layout is assumed.
        second = _id()
        dates = _days("2027-08-01", 512)
        cal.accept(1, "CREATE", second, dates[0], "DAILY", len(dates), "before")
        change = _encoded("FUTURE", second, 1, dates[1], "2027-09-01", "after")
        with cal.connect() as sock:
            try:
                with_sigstop_pause(cal.proc, lambda: sock.sendall(change))
            except OSError as exc:
                raise CandidateProgramError(f"interrupted edit could not be staged: {exc}") from exc
            cal.restart()
        prior = [(d, d, "before") for d in dates]
        updated = prior[:1] + [(d, day, "after") for d, day in zip(dates[1:], _days("2027-09-01", 511))]
        snapshot = cal.call("VIEW", second, *WINDOW)
        _check(snapshot in ((1, prior), (2, updated)), "interrupted FUTURE was only partially applied")
        if snapshot == (1, prior):
            cal.accept(2, "FUTURE", second, 1, dates[1], "2027-09-01", "after")
        cal.reject("CANCEL", second, 1, dates[-1])
        cal.accept(3, "CANCEL", second, 1, dates[0])
        cal.restart()
        cal.view(second, 3, updated[1:])
        cal.view(uid, 6, rows)
        ctx.checkpoint(self.crash_scenarios[2])


register_program_service(RecurringCalendar())
