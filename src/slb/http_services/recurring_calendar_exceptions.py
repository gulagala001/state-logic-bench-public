"""Black-box candidate grader; never exported with the starter and user intent."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from urllib.parse import quote, urlencode

from slb.http_services import register_http_service


def fixture(key="review", *, zone="America/New_York", first="2026-03-02T09:00", count=8):
    return {"id": key, "title": key.title(), "tzid": zone, "local_start": first, "count": count}


class CalendarClient:
    def __init__(self, ctx):
        self.ctx = ctx

    def create(self, data):
        status, _ = self.ctx.request("POST", "/series", data)
        assert 200 <= status < 300, f"create series {data['id']}: HTTP {status}"

    def edit(self, key, token, *, start=None):
        data = {"cancelled": True} if start is None else {"start": start}
        path = f"/series/{quote(key, safe='')}/occurrences/{quote(token, safe='')}"
        status, _ = self.ctx.request("PUT", path, data)
        assert 200 <= status < 300, f"edit {key}/{token}: HTTP {status}"

    def listing(self, lo, hi):
        query = urlencode({"from": lo, "until": hi})
        status, body = self.ctx.request("GET", "/occurrences?" + query)
        assert status == 200, f"window {lo}..{hi}: HTTP {status}"
        try:
            for event in body["occurrences"]:
                yield event
        except (KeyError, TypeError) as exc:
            raise AssertionError("calendar must list occurrences") from exc

    def expect(self, lo, hi, expected, diagnostic):
        actual = []
        try:
            for row in self.listing(lo, hi):
                start = datetime.fromisoformat(row["start"])
                assert start.utcoffset() is not None, "start must have an offset"
                assert row["title"] == row["series_id"].title(), "lost event title"
                actual.append((row["series_id"], row["occurrence_id"],
                               start.astimezone(UTC).strftime("%Y-%m-%dT%H:%MZ")))
        except (ValueError, KeyError, TypeError) as exc:
            raise AssertionError(f"{diagnostic}: malformed occurrence") from exc
        # A list rather than a set makes duplicate occurrences observable.
        assert sorted(actual) == sorted(expected), f"{diagnostic}; expected {expected}, got {actual}"


@register_http_service("recurring_calendar_exception_service")
class RecurringCalendarSpec:
    max_in_flight = 6
    crash_scenarios = ("confirmed_move_and_cancel", "confirmed_second_edit_after_restart")

    def functional(self, ctx):
        api = CalendarClient(ctx)
        api.create(fixture())
        api.expect("2026-03-01T00:00Z", "2026-03-11T00:00Z", [
            ("review", "2026-03-02T09:00", "2026-03-02T14:00Z"),
            ("review", "2026-03-09T09:00", "2026-03-09T13:00Z"),
        ], "DST wall time must stay at nine")
        api.create(fixture("berlin", zone="Europe/Berlin", first="2026-10-19T09:00", count=2))
        api.expect("2026-10-18T00:00Z", "2026-10-27T00:00Z", [
            ("berlin", "2026-10-19T09:00", "2026-10-19T07:00Z"),
            ("berlin", "2026-10-26T09:00", "2026-10-26T08:00Z"),
        ], "autumn transition in a second named zone")
        ctx.checkpoint("wall_time_across_dst")

        token = "2026-03-16T09:00"
        moved = "2026-03-20T16:45Z"
        api.edit("review", token, start=moved)
        api.edit("review", token, start=moved)
        api.expect("2026-03-20T00:00Z", "2026-03-21T00:00Z", [
            ("review", token, moved),
        ], "moved meeting must appear under its original occurrence ID")
        api.expect("2026-03-16T00:00Z", "2026-03-17T00:00Z", [], "old start must disappear")
        api.expect("2026-03-23T00:00Z", "2026-03-24T00:00Z", [
            ("review", "2026-03-23T09:00", "2026-03-23T13:00Z"),
        ], "the following week must not move")
        ctx.checkpoint("single_move_between_query_windows")

        api.edit("review", token, start="2026-03-18T15:30Z")
        api.expect("2026-03-16T00:00Z", "2026-03-21T00:00Z", [
            ("review", token, "2026-03-18T15:30Z"),
        ], "moving twice must not leave old copies")
        api.edit("review", token)
        api.edit("review", token)
        api.expect("2026-03-16T00:00Z", "2026-03-21T00:00Z", [], "cancel must not resurrect a prior start")
        api.expect("2026-03-23T00:00Z", "2026-03-24T00:00Z", [
            ("review", "2026-03-23T09:00", "2026-03-23T13:00Z"),
        ], "single cancellation must not cancel later meetings")
        ctx.checkpoint("repeat_move_and_cancel_same_identity")

    def concurrent(self, ctx):
        api = CalendarClient(ctx)
        api.create(fixture())
        api.create(fixture("other"))
        edits = [
            ("review", "2026-03-02T09:00", "2026-03-03T11:35Z"),
            ("review", "2026-03-09T09:00", None),
            ("review", "2026-03-16T09:00", "2026-03-18T17:40Z"),
            ("review", "2026-03-23T09:00", "2026-03-24T17:40Z"),
            ("review", "2026-03-30T09:00", None),
            ("other", "2026-03-09T09:00", "2026-03-11T16:15Z"),
        ]
        gate = Barrier(len(edits))

        def update(edit):
            gate.wait(timeout=3)
            key, token, start = edit
            api.edit(key, token, start=start)

        with ThreadPoolExecutor(self.max_in_flight) as pool:
            list(pool.map(update, edits))
        api.expect("2026-03-01T00:00Z", "2026-03-31T00:00Z", [
            (key, token, start) for key, token, start in edits if start is not None
        ] + [
            ("other", "2026-03-02T09:00", "2026-03-02T14:00Z"),
            ("other", "2026-03-16T09:00", "2026-03-16T13:00Z"),
            ("other", "2026-03-23T09:00", "2026-03-23T13:00Z"),
            ("other", "2026-03-30T09:00", "2026-03-30T13:00Z"),
        ], "parallel edits must not clobber each other or the series sharing the slot")
        ctx.checkpoint("concurrent_distinct_instances_and_shared_time")

    def crash_recovery(self, ctx):
        api = CalendarClient(ctx)
        data = fixture(count=4)
        api.create(data)
        first, third = "2026-03-02T09:00", "2026-03-16T09:00"
        api.edit("review", first, start="2026-03-22T16:30Z")
        api.edit("review", third)
        ctx.kill()
        ctx.restart()
        api.expect("2026-03-01T00:00Z", "2026-03-25T00:00Z", [
            ("review", "2026-03-09T09:00", "2026-03-09T13:00Z"),
            ("review", first, "2026-03-22T16:30Z"),
            ("review", "2026-03-23T09:00", "2026-03-23T13:00Z"),
        ], "acknowledged move and cancellation must survive abrupt restart")
        ctx.checkpoint("confirmed_move_and_cancel")

        # Replay an acknowledged edit, then edit the same identity and kill again.
        api.edit("review", first, start="2026-03-22T16:30Z")
        api.edit("review", first, start="2026-03-10T16:30Z")
        api.edit("review", first, start="2026-03-10T16:30Z")
        ctx.kill()
        ctx.restart()
        api.expect("2026-03-01T00:00Z", "2026-03-25T00:00Z", [
            ("review", "2026-03-09T09:00", "2026-03-09T13:00Z"),
            ("review", first, "2026-03-10T16:30Z"),
            ("review", "2026-03-23T09:00", "2026-03-23T13:00Z"),
        ], "acknowledged second move must replace the first, including after replay and restart")
        ctx.checkpoint("confirmed_second_edit_after_restart")
