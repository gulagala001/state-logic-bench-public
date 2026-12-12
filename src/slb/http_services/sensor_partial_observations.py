"""Maintainer-only black-box checks for the sensor history candidate."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib.parse import quote, urlencode


def path(series, **query):
    route = "/series/" + quote(series, safe="") + "/points"
    return route + ("?" + urlencode(query) if query else "")


def send(ctx, series, clock, fields, report_id):
    return ctx.request("POST", path(series), {"time": clock, "fields": fields, "report_id": report_id})


def save(ctx, series, clock, fields, report_id):
    status, _ = send(ctx, series, clock, fields, report_id)
    assert 200 <= status < 300, f"valid report rejected for {series}/{report_id}: HTTP {status}"


def read(ctx, series, **query):
    status, body = ctx.request("GET", path(series, **query))
    assert status == 200, f"history query failed for {series}: HTTP {status}"
    assert body.get("series") == series, f"wrong series in history response for {series}: {body!r}"
    rows = body.get("points")
    assert isinstance(rows, list), f"history needs a points array: {body!r}"
    return rows


def expect(ctx, series, records, message, **query):
    rows = read(ctx, series, **query)
    expected = [{"time": time, "fields": fields} for time, fields in sorted(records.items())]
    assert all(isinstance(row, dict) and "time" in row and "fields" in row for row in rows), (
        f"{message}: expected time and fields in each history row, got {rows!r}"
    )
    observed = [{"time": row["time"], "fields": row["fields"]} for row in rows]
    assert observed == expected, f"{message}: expected {expected!r}, got {observed!r}"


from slb.http_services import register_http_service


@register_http_service("sensor_partial_observations_service")
class SensorPartialObservations:
    max_in_flight = 8
    crash_scenarios = ("delivered_history_survives", "late_replay_survives_restart")

    def functional(self, ctx):
        a, b, t = "windward/mast", "engine-room", 870255
        save(ctx, a, t, {"temp": 14.5}, "a-1")
        save(ctx, a, t, {"humidity": 52}, "a-2")
        expect(ctx, a, {t: {"temp": 14.5, "humidity": 52}}, "partial readings must merge")
        save(ctx, a, t, {"temp": 15}, "a-3")
        save(ctx, a, t - 10, {"temp": 13}, "a-4")
        save(ctx, a, t + 20, {"temp": 16}, "a-5")
        expect(ctx, a, {t: {"temp": 15, "humidity": 52}},
               "a correction changes only supplied fields and window bounds are half-open",
               start=t, end=t + 20)
        ctx.checkpoint("merge_correct_and_window")

        save(ctx, b, t, {"temp": 32, "vibration": 2}, "a-1")
        expect(ctx, b, {t: {"temp": 32, "vibration": 2}}, "second series should be readable")
        expect(ctx, a, {t: {"temp": 15, "humidity": 52}},
               "same timestamp from another series must not change this series", start=t, end=t + 1)
        ctx.checkpoint("series_isolation")

        save(ctx, a, t, {"temp": 14.5}, "a-1")
        expect(ctx, a, {t: {"temp": 15, "humidity": 52}},
               "replaying an acknowledged report must not undo later correction", start=t, end=t + 1)
        status, _ = send(ctx, a, t, {"temp": 40}, "a-1")
        assert 400 <= status < 500, f"changed report reused its id: expected client rejection, got {status}"
        expect(ctx, a, {t: {"temp": 15, "humidity": 52}},
               "conflicting replay changed committed history", start=t, end=t + 1)
        ctx.checkpoint("safe_replay")

    def concurrent(self, ctx):
        a, b, t = "instrument-a", "instrument-b", 380011
        halfway = self.max_in_flight // 2
        fields = {f"probe{i}": i + 100 for i in range(self.max_in_flight)}
        base = {"epoch": 1}
        save(ctx, a, t, base, "seed")

        def race(start, recv):
            name = f"probe{start}"
            series = a if start < halfway else b
            recv.wait(timeout=4)
            save(ctx, series, t, {name: fields[name]}, f"burst-{start}")

        with ThreadPoolExecutor(max_workers=self.max_in_flight) as pool:
            for _ in range(2):
                recv = Barrier(self.max_in_flight)
                pending = [pool.submit(race, i, recv) for i in range(self.max_in_flight)]
                for call in pending:
                    call.result()
        expect(ctx, a, {t: base | {f"probe{i}": fields[f"probe{i}"] for i in range(halfway)}},
               "concurrent disjoint fields must not be lost")
        expect(ctx, b, {t: {f"probe{i}": fields[f"probe{i}"]
                            for i in range(halfway, self.max_in_flight)}},
               "other series should accept writes under a concurrent burst")
        ctx.checkpoint("disjoint_field_writers")

        # Correlated fields in one report must become visible together. Racing
        # client calls only assert outcomes independent of read/write ordering.
        for index in range(1, 9):
            gate = Barrier(2)
            bundle = {"counter": index, "crosscheck": -index}

            def update():
                gate.wait(timeout=4)
                save(ctx, a, t, bundle, f"update-{index}")

            def observe():
                gate.wait(timeout=4)
                rows = read(ctx, a, start=t, end=t + 1)
                assert len(rows) == 1, f"unexpected number of points while writing: {rows!r}"
                found = rows[0]["fields"]
                counter, marker = found.get("counter"), found.get("crosscheck")
                if index == 1 and counter is None and marker is None:
                    return
                assert counter in (index - 1, index) and marker == -counter, (
                    f"single report exposed a torn view: counter={counter!r}, crosscheck={marker!r}"
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                seen = pool.submit(observe)
                wrote = pool.submit(update)
                seen.result()
                wrote.result()
        current = base | {f"probe{i}": fields[f"probe{i}"] for i in range(halfway)}
        expect(ctx, a, {t: current | bundle}, "latest full report must be visible after acknowledgment")
        ctx.checkpoint("atomic_point_view")

    def crash_recovery(self, ctx):
        a, b, t = "freezer", "doorway", 780122
        save(ctx, a, t, {"door_open": 0, "temp": -12}, "batch-1")
        save(ctx, a, t, {"temp": -13}, "operator-1")
        save(ctx, b, t, {"temp": 17, "humidity": 26}, "batch-1")
        ctx.kill()
        ctx.restart()
        expect(ctx, a, {t: {"door_open": 0, "temp": -13}}, "acknowledged field updates lost after SIGKILL")
        expect(ctx, b, {t: {"temp": 17, "humidity": 26}}, "second series history lost after SIGKILL")
        ctx.checkpoint("delivered_history_survives")
        save(ctx, a, t, {"temp": -12, "door_open": 0}, "batch-1")
        expect(ctx, a, {t: {"door_open": 0, "temp": -13}}, "receipt must survive restart and reject stale replay")
        save(ctx, a, t + 1, {"temp": -13.2}, "batch-2")
        save(ctx, a, t, {"temp": -14}, "operator-2")
        ctx.kill()
        ctx.restart()
        save(ctx, a, t + 1, {"temp": -13.2}, "batch-2")
        expect(ctx, a, {t: {"door_open": 0, "temp": -14}, t + 1: {"temp": -13.2}},
               "restarted service must accept fresh reports and retain corrected history")
        ctx.checkpoint("late_replay_survives_restart")
