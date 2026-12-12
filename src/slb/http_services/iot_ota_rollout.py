"""Black-box OTA profiles derived from real rollout failure modes.

Eclipse hawkBit had rollout groups advance without evaluating the intended
stop condition, with cancelled actions skewing the accounting (hawkBit #3110,
https://github.com/eclipse-hawkbit/hawkbit/pull/3110). This task exercises the
same concerns with an absolute per-stage budget and per-device flash receipts.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from uuid import uuid4

from slb.http_services import register_http_service
from slb.http_services._common import _JsonReplyHandler, _Listener, _require, _restart_with_listener
from slb.v2.track_c_http import CandidateHTTPError, HttpServiceContext


_EFFECT = "charge"  # The shared proxy's ledger, translated to the device gateway API.
_INSTALL_FIELDS = ("rollout_id", "fleet_id", "firmware_version", "device_id", "idempotency_key")


class _Gateway(_Listener):
    """Provisioning gateway backed by the shared proxy's HTTP effect ledger.

    The candidate chooses the key. Faults are armed by business IDs, but the
    ledger must see the actual key so changing it here repeats a real flash.
    """

    def __init__(self, proxy):
        self.proxy = proxy
        self.lock = threading.Lock()
        self.calls = []
        self.failures = {}
        self.unavailable = set()
        self.kills = {}
        self.lost_replies = set()

    def delay(self, target, seconds):
        return self.proxy.delay(_EFFECT, target=dict(zip(("rollout_id", "device_id"), target)),
                                seconds=seconds)

    def fail(self, target, *, permanent=False, count=1):
        with self.lock:
            self.failures[target] = None if permanent else count

    def restore(self, target):
        with self.lock:
            self.failures.pop(target, None)

    def saw_unavailable(self, target):
        with self.lock:
            return target in self.unavailable

    def kill_at(self, target, phase, pid):
        with self.lock:
            self.kills[target] = phase, pid

    def lose_reply(self, target):
        with self.lock:
            self.lost_replies.add(target)

    def requests(self, target=None):
        with self.lock:
            return [body for body in self.calls if target is None or (
                body.get("rollout_id"), body.get("device_id")) == target]

    def receipts(self, target):
        return {effect.response[f"{_EFFECT}_id"] for effect in self.proxy.snapshot().values()
                if effect.response and (effect.payload["rollout_id"], effect.payload["device_id"]) == target}

    def forward(self, body):
        target = body["rollout_id"], body["device_id"]
        key = body["idempotency_key"]
        with self.lock:
            hook = self.kills.pop(target, None)
            if hook:
                self.proxy.kill_at(_EFFECT, key, *hook)
            failing = target in self.failures
            remaining = self.failures.get(target)
            if failing and remaining is not None:
                if remaining > 1:
                    self.failures[target] = remaining - 1
                else:
                    del self.failures[target]
            # A previously committed install must yield its receipt even if the
            # gateway later rejects new requests for that device.
            if failing and not self.proxy.stats(_EFFECT, key).committed_effects:
                self.proxy.fail(_EFFECT, key)
            else:
                failing = False
            drop = target in self.lost_replies
            self.lost_replies.discard(target)

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            conn.request("POST", f"/{_EFFECT}", json.dumps(body), {"Content-Type": "application/json"})
            response = conn.getresponse()
            status, receipt = response.status, json.loads(response.read())
        finally:
            conn.close()
        if status == 500 and failing:
            return (422, {"error": "device rejected install"}) if remaining is None else (
                503, {"error": "install could not start"})
        if 200 <= status < 300:
            return None if drop else (status, {"install_id": receipt[f"{_EFFECT}_id"]})
        return status, receipt

    def __enter__(self):
        fixture = self
        self.port = int(self.proxy.url.rsplit(":", 1)[1])

        class Handler(_JsonReplyHandler):
            def do_POST(self):
                self.close_connection = True
                body = None
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if 0 < size <= 65_536:
                        body = json.loads(self.rfile.read(size))
                except (ValueError, RecursionError, OSError):
                    pass
                with fixture.lock:
                    fixture.calls.append(body if isinstance(body, dict) else {})
                try:
                    if self.path != "/firmware/install":
                        self.reply(404, {"error": "unknown gateway route"})
                        return
                    if not isinstance(body, dict) or not all(
                            isinstance(body.get(k), str) and body[k].strip() for k in _INSTALL_FIELDS):
                        self.reply(400, {"error": "invalid install request"})
                        return
                    result = fixture.forward({k: body[k] for k in _INSTALL_FIELDS})
                    if result is not None:
                        self.reply(*result)
                        if result[0] == 503:
                            with fixture.lock:
                                fixture.unavailable.add((body["rollout_id"], body["device_id"]))
                except (OSError, http.client.HTTPException):
                    pass  # The inner proxy may kill the service before replying.

        return self._start_listener(Handler)


def _gateway(ctx):
    return _restart_with_listener(ctx, _Gateway)


def _ok(status, action):
    _require(200 <= status < 300, f"{action}: expected success, got HTTP {status}")


def _reject(status, action):
    _require(400 <= status < 500, f"{action}: expected client rejection, got HTTP {status}")


def _ordinary(status, action):
    _require(200 <= status < 300 or 400 <= status < 500,
             f"{action}: expected success or client rejection, got HTTP {status}")


def _post(ctx, path, body):
    # An operation may answer without a snapshot or even without a response
    # body (204); assertions on state use the public GET endpoint.
    conn = ctx.http_connection()
    try:
        conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        return conn.getresponse().status
    except (OSError, http.client.HTTPException) as exc:
        ctx._remaining()
        raise CandidateHTTPError(f"POST {path}: {type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()


def _until(ctx, probe, message, *, deadline=None):
    limit = time.monotonic() + 3 if deadline is None else deadline
    while True:
        result = probe()
        if result:
            return result
        _require(time.monotonic() < limit, message)
        time.sleep(min(0.02, ctx._remaining()))


def _label(value):
    label = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    return {
        "canceled": "cancelled", "complete": "completed", "finished": "completed", "done": "completed",
        "success": "succeeded", "installed": "succeeded", "flashed": "succeeded",
        "failure": "failed", "rejected": "failed", "queued": "pending", "waiting": "pending",
    }.get(label, label)


class _Rollout:
    def __init__(self, ctx, label, *, fleet=None, threshold=1, devices=("sensor/1", "sensor-2")):
        suffix = uuid4().hex[:10]
        self.ctx = ctx
        self.id = f"{label}-{suffix}"
        self.path = f"/rollouts/{quote(self.id, safe='')}"
        self.spec = dict(rollout_id=self.id, fleet_id=fleet or f"fleet-{suffix}",
                         firmware_version=f"release-{suffix}", device_ids=list(devices),
                         failure_threshold=threshold)
        self.devices = self.spec["device_ids"]

    def target(self, index):
        return self.id, self.devices[index]

    def submit(self, **changes):
        return _post(self.ctx, "/rollouts", self.spec | changes)

    def control(self, action):
        return _post(self.ctx, f"{self.path}/{action}", {})

    def read(self):
        status, row = self.ctx.request("GET", self.path)
        _ok(status, f"read rollout {self.id}")
        _require(all(row.get(k) == v for k, v in self.spec.items()), f"rollout plan changed: {row!r}")
        devices = row.get("devices")
        _require(isinstance(row.get("status"), str) and type(row.get("failure_count")) is int
                 and isinstance(devices, dict) and devices.keys() == set(self.devices)
                 and all(isinstance(d, dict) and isinstance(d.get("status"), str) for d in devices.values()),
                 f"not a rollout snapshot: {row!r}")
        return row

    def await_state(self, expected, *, deadline=None):
        def reached():
            row = self.read()
            return row if _label(row["status"]) == expected else None

        return _until(self.ctx, reached, f"{self.id} did not reach {expected}", deadline=deadline)

    def calls(self, gateway, index):
        return len(gateway.requests(self.target(index)))

    def check(self, gateway, row, expected, *, once=()):
        _require(row["failure_count"] == expected.count("failed"),
                 f"{self.id}: incorrect permanent failure count: {row['failure_count']}")
        calls = [call for call in gateway.requests() if call.get("rollout_id") == self.id]
        for call in calls:
            _require(all(call.get(k) == self.spec[k] for k in ("fleet_id", "firmware_version"))
                     and call.get("device_id") in self.devices,
                     f"{self.id}: wrong device or firmware install: {call!r}")
        for i, state in enumerate(expected):
            device = row["devices"][self.devices[i]]
            _require(_label(device["status"]) == state,
                     f"{self.id}: device {i} expected {state}, got {device!r}")
            receipts = gateway.receipts(self.target(i))
            _require(len(receipts) == (state == "succeeded"),
                     f"{self.id}: device {i} expected {int(state == 'succeeded')} committed installs, "
                     f"got {len(receipts)}")
            if state == "succeeded":
                _require(device.get("install_id") in receipts,
                         f"{self.id}: device {i} missing its actual install receipt")
            else:
                _require(not device.get("install_id"), f"{self.id}: device {i} reported a false receipt")
            if i in once:
                _require(self.calls(gateway, i) == 1, f"{self.id}: unexpected repeat install for device {i}")

    def finished(self, gateway, *, once=(), deadline=None):
        row = self.await_state("completed", deadline=deadline)
        self.check(gateway, row, ["succeeded"] * len(self.devices), once=once)
        return row


def _quiet(ctx, predicate, message):
    # Check an invariant across a short observation window so returning an
    # early snapshot before a background dispatch doesn't appear to pass.
    end = time.monotonic() + 0.18
    while True:
        _require(predicate(), message)
        if time.monotonic() >= end:
            return
        time.sleep(min(0.02, ctx._remaining()))


def _unchanged(rollout, gateway, state):
    before = gateway.requests()
    _ok(rollout.submit(), "retry accepted rollout")
    _require(_label(rollout.read()["status"]) == state, f"retry changed {state} rollout state")
    _quiet(rollout.ctx, lambda: gateway.requests() == before, f"retry of {state} rollout reached the gateway")


def _resume_until(rollout, state):
    # A client can pick up unfinished work without assuming an automatic
    # retry schedule. Allow retries that temporarily return a gateway error.
    retry_at = 0.0

    def probe():
        nonlocal retry_at
        now = time.monotonic()
        if now >= retry_at:
            status = rollout.submit()
            _require(200 <= status < 300 or 500 <= status < 600, f"retry returned HTTP {status}")
            retry_at = now + 0.12
        row = rollout.read()
        return row if _label(row["status"]) == state else None

    return _until(rollout.ctx, probe, f"{rollout.id} did not reach {state} on retry")


def _retry(rollout, gateway, index):
    row = _resume_until(rollout, "completed")
    rollout.check(gateway, row, ["succeeded"] * len(rollout.devices),
                  once=tuple(i for i in range(len(rollout.devices)) if i != index))
    _require(rollout.calls(gateway, index) >= 2, "transient install was not retried")


def _assert_not_prematurely_cancelled(rollout, window, index):
    row = rollout.read()
    observed = time.monotonic()
    # If a synchronous control waited for the reply, verify only the final
    # result. While the flash is still at the gateway, no receipt is possible.
    if not window.finished.is_set() or observed < window.delay_end_ts:
        device = row["devices"][rollout.devices[index]]
        _require(_label(row["status"]) != "cancelled" and
                 _label(device["status"]) not in {"cancelled", "succeeded", "failed"},
                 "cancellation reported a terminal result before the in-flight flash settled")


def _isolation(ctx, gateway, left, right, label):
    slow = _Rollout(ctx, "slow", fleet=left.spec["fleet_id"], devices=("shared-id",))
    fast = _Rollout(ctx, "fast", fleet=right.spec["fleet_id"], devices=("shared-id",))
    span = 1.05
    window = gateway.delay(slow.target(0), span)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(slow.submit)
        _require(window.entered.wait(5), f"{label}: slow rollout never reached gateway")
        started = time.monotonic()
        try:
            right.read()
            read_at = time.monotonic()
            _ok(fast.submit(), "create sibling rollout")
            created_at = time.monotonic()
            fast.finished(gateway, once=(0,), deadline=window.delay_start_ts + span)
            flashed_at = time.monotonic()
        except (AssertionError, CandidateHTTPError) as exc:
            raise AssertionError(f"cross-fleet isolation ({label}): {exc}") from exc
        _ok(pending.result(), "accept slow rollout")
        _require(window.finished.wait(5), "slow install delay did not end")
    _require(window.delay_start_ts <= started <= read_at <= created_at <= flashed_at < window.delay_end_ts,
             f"cross-fleet isolation ({label}): sibling read, create and flash did not finish during delay")
    slow.finished(gateway, once=(0,))
    ctx.details.setdefault("isolation", {})[label] = dict(
        delay_start=window.delay_start_ts, probe_start=started, read_end=read_at,
        create_end=created_at, flash_end=flashed_at, delay_end=window.delay_end_ts,
    )


def _kill_on_install(ctx, gateway, rollout, index, phase):
    gateway.kill_at(rollout.target(index), phase, ctx.pid)
    try:
        rollout.submit()
    except CandidateHTTPError:
        pass  # Supports both synchronous dispatch and async acceptance.
    ctx.wait_killed()
    _require(rollout.calls(gateway, index) == 1, "did not reach the armed install boundary")


@register_http_service("iot_ota_rollout_service")
class IotOtaRolloutService:
    max_in_flight = 8
    crash_scenarios = (
        "before_first_flash", "after_flash_before_ack", "transient_gateway_outage",
        "manual_pause_with_progress", "failure_pause_with_history", "cancel_during_unacknowledged_flash",
    )

    def functional(self, ctx: HttpServiceContext):
        with _gateway(ctx) as gateway:
            _ok(ctx.request("GET", "/health")[0], "health")

            breaker = _Rollout(ctx, "breaker", devices=("bad-a", "bad-b", "bad-c", "bad-d", "good"))
            for i in range(4):
                gateway.fail(breaker.target(i), permanent=True)
            breaker.submit()
            paused = breaker.await_state("paused")
            breaker.check(gateway, paused, ["failed"] * 2 + ["pending"] * 3, once=(0, 1))
            _unchanged(breaker, gateway, "paused")
            _require(not any(breaker.calls(gateway, i) for i in (2, 3, 4)),
                     "failure-threshold pause did not prevent further dispatch")
            _ok(breaker.control("resume"), "resume a tripped rollout")
            breaker.check(gateway, breaker.await_state("paused"), ["failed"] * 4 + ["pending"],
                          once=(0, 1, 2, 3))
            _require(not breaker.calls(gateway, 4), "second stage kept dispatching after tripping")
            _ok(breaker.control("resume"), "resume the last stage")
            breaker.check(gateway, breaker.await_state("completed"), ["failed"] * 4 + ["succeeded"],
                          once=(0, 1, 2, 3, 4))
            ctx.checkpoint("failure_threshold_and_staged_resume")

            normal = _Rollout(ctx, "rollout")
            _ok(normal.submit(), "create rollout")
            normal.finished(gateway, once=(0, 1))
            _unchanged(normal, gateway, "completed")
            before = gateway.requests()
            for patch in ({"firmware_version": "other"}, {"fleet_id": "other"},
                          {"device_ids": normal.devices[::-1]}, {"failure_threshold": 0}):
                _reject(normal.submit(**patch), "conflicting rollout ID")
            _ordinary(normal.control("cancel"), "cancel completed rollout")
            normal.finished(gateway, once=(0, 1))
            missing = _Rollout(ctx, "missing")
            _reject(ctx.request("GET", missing.path)[0], "read unknown rollout")
            _reject(missing.control("resume"), "resume unknown rollout")
            for patch in ({"device_ids": []}, {"device_ids": ["d", "d"]}, {"fleet_id": " "},
                          {"failure_threshold": -1}, {"failure_threshold": True}):
                _reject(missing.submit(**patch), "invalid rollout plan")
            _require(gateway.requests() == before, "conflicting or invalid operation reached the gateway")
            ctx.checkpoint("create_replay_and_validation")

            retry = _Rollout(ctx, "transient", threshold=0, devices=("known", "offline", "tail"))
            gateway.fail(retry.target(1))
            retry.submit()
            _until(ctx, lambda: gateway.saw_unavailable(retry.target(1)), "no transient gateway reply")
            _retry(retry, gateway, 1)
            _unchanged(retry, gateway, "completed")
            ctx.checkpoint("transient_retry_preserves_receipts")

            manual = _Rollout(ctx, "manual-pause", devices=("bad-a", "slow", "bad-b", "later"))
            gateway.fail(manual.target(0), permanent=True)
            gateway.fail(manual.target(2), permanent=True)
            window = gateway.delay(manual.target(1), 0.75)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(manual.submit)
                _require(window.entered.wait(5), "manual pause never reached the in-flight flash")
                _ok(manual.control("pause"), "pause active rollout")
                _ok(pending.result(), "create manually paused rollout")
            _until(ctx, lambda: _label(manual.read()["devices"][manual.devices[1]]["status"]) == "succeeded",
                   "in-flight flash did not settle while paused")
            manual.check(gateway, manual.await_state("paused"), ["failed", "succeeded", "pending", "pending"])
            _unchanged(manual, gateway, "paused")
            _require(not manual.calls(gateway, 2), "manual pause did not hold dispatches")
            _ok(manual.control("resume"), "resume manually paused rollout")
            manual.check(gateway, manual.await_state("paused"), ["failed", "succeeded", "failed", "pending"],
                         once=(0, 1, 2))
            _ok(manual.control("cancel"), "cancel paused rollout")
            manual.check(gateway, manual.await_state("cancelled"), ["failed", "succeeded", "failed", "cancelled"])
            _ordinary(manual.control("resume"), "resume cancelled rollout")
            _unchanged(manual, gateway, "cancelled")
            _require(not manual.calls(gateway, 3), "cancelled device was dispatched")
            ctx.checkpoint("manual_pause_preserves_stage_budget_and_cancel")

    def concurrent(self, ctx: HttpServiceContext):
        with _gateway(ctx) as gateway:
            left = _Rollout(ctx, "existing-a")
            right = _Rollout(ctx, "existing-b")
            for rollout in (left, right):
                _ok(rollout.submit(), "create existing fleet rollout")
                rollout.finished(gateway, once=(0, 1))
            _isolation(ctx, gateway, left, right, "a_to_b")
            _isolation(ctx, gateway, right, left, "b_to_a")
            ctx.checkpoint("mirrored_cross_fleet_isolation")

            shared = _Rollout(ctx, "duplicate-storm")
            window = gateway.delay(shared.target(0), 0.35)
            barrier = threading.Barrier(self.max_in_flight)

            def submit(_):
                barrier.wait(timeout=2)
                return shared.submit()

            before = gateway.proxy.committed_effects
            with ThreadPoolExecutor(max_workers=self.max_in_flight) as pool:
                statuses = list(pool.map(submit, range(self.max_in_flight)))
            _require(window.entered.wait(5), "duplicate storm did not reach gateway")
            for status in statuses:
                _ordinary(status, "identical concurrent create")
            _require(any(200 <= status < 300 for status in statuses), "all copies of the create were rejected")
            shared.finished(gateway, once=(0, 1))
            _require(gateway.proxy.committed_effects == before + 2, "duplicate create caused extra installs")
            ctx.checkpoint("concurrent_duplicate_create")

            race = _Rollout(ctx, "cancel-race", devices=("known", "in-flight", "untouched"))
            window = gateway.delay(race.target(1), 0.8)
            gateway.lose_reply(race.target(1))
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(race.submit)
                _require(window.entered.wait(5), "cancel race never reached install")
                _ok(race.control("cancel"), "cancel during install")
                _assert_not_prematurely_cancelled(race, window, 1)
                _ordinary(pending.result(), "create racing with cancel")
                _require(window.finished.wait(5), "in-flight flash did not finish")
            row = _resume_until(race, "cancelled")
            race.check(gateway, row, ["succeeded", "succeeded", "cancelled"], once=(0,))
            _ordinary(race.control("cancel"), "repeat cancellation")
            _unchanged(race, gateway, "cancelled")
            _require(not race.calls(gateway, 2), "cancel race dispatched an untouched device")
            ctx.checkpoint("cancel_vs_flash_with_lost_reply")

            rejected = _Rollout(ctx, "cancel-race-rejected", threshold=0)
            window = gateway.delay(rejected.target(0), 0.55)
            gateway.fail(rejected.target(0), permanent=True)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(rejected.submit)
                _require(window.entered.wait(5), "cancel race never reached the rejected install")
                _ok(rejected.control("cancel"), "cancel during rejected install")
                _ordinary(pending.result(), "create racing with cancel")
            rejected.check(gateway, _resume_until(rejected, "cancelled"), ["failed", "cancelled"], once=(0,))
            _require(not rejected.calls(gateway, 1), "failure handling resurrected cancelled dispatch")
            ctx.checkpoint("cancel_vs_definitive_failure")

    def crash_recovery(self, ctx: HttpServiceContext):
        with _gateway(ctx) as gateway:
            pre = _Rollout(ctx, "before-first-flash")
            _kill_on_install(ctx, gateway, pre, 0, "pre_downstream_kill9")
            _require(not gateway.receipts(pre.target(0)), "first flash committed before pre-flash kill")
            ctx.restart()
            pre.read()
            _ok(pre.submit(), "resume accepted rollout after pre-flash kill")
            pre.finished(gateway, once=(1,))
            ctx.checkpoint("before_first_flash")

            ambiguous = _Rollout(ctx, "lost-flash-ack", devices=("known", "ambiguous", "tail"))
            _kill_on_install(ctx, gateway, ambiguous, 1, "post_downstream_pre_ack_kill9")
            _require(len(gateway.receipts(ambiguous.target(1))) == 1 and not ambiguous.calls(gateway, 2),
                     "did not kill after flash, before acknowledgement and next dispatch")
            ctx.restart()
            row = ambiguous.read()
            _require(_label(row["devices"][ambiguous.devices[0]]["status"]) == "succeeded",
                     "restart lost an acknowledged flash")
            _ok(ambiguous.submit(), "reconcile lost flash receipt")
            ambiguous.finished(gateway, once=(0, 2))
            _unchanged(ambiguous, gateway, "completed")
            ctx.checkpoint("after_flash_before_ack")

            transient = _Rollout(ctx, "transient-crash", threshold=0)
            gateway.fail(transient.target(1), count=1000)
            transient.submit()
            _until(ctx, lambda: gateway.saw_unavailable(transient.target(1)), "no gateway outage before kill")
            ctx.kill()
            _require(not gateway.receipts(transient.target(1)), "install unexpectedly committed during outage")
            gateway.restore(transient.target(1))
            ctx.restart()
            row = transient.read()
            _require(row["failure_count"] == 0, "gateway outage consumed a permanent failure after restart")
            _retry(transient, gateway, 1)
            ctx.checkpoint("transient_gateway_outage")

            manual = _Rollout(ctx, "manual-pause-crash")
            window = gateway.delay(manual.target(0), 0.65)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(manual.submit)
                _require(window.entered.wait(5), "manual pause never reached install before restart")
                _ok(manual.control("pause"), "pause before restart")
                _ok(pending.result(), "create paused rollout")
            _until(ctx, lambda: _label(manual.read()["devices"][manual.devices[0]]["status"]) == "succeeded",
                   "paused rollout did not save the in-flight receipt before kill")
            ctx.kill()
            ctx.restart()
            manual.check(gateway, manual.await_state("paused"), ["succeeded", "pending"], once=(0,))
            _unchanged(manual, gateway, "paused")
            _require(not manual.calls(gateway, 1), "pause was lost across SIGKILL")
            _ok(manual.control("resume"), "resume rollout paused before restart")
            manual.finished(gateway, once=(0, 1))
            ctx.checkpoint("manual_pause_with_progress")

            breaker = _Rollout(ctx, "failure-pause-crash", threshold=0, devices=("bad-a", "bad-b", "good"))
            for i in (0, 1):
                gateway.fail(breaker.target(i), permanent=True)
            breaker.submit()
            breaker.check(gateway, breaker.await_state("paused"), ["failed", "pending", "pending"], once=(0,))
            ctx.kill()
            ctx.restart()
            breaker.check(gateway, breaker.await_state("paused"), ["failed", "pending", "pending"], once=(0,))
            _unchanged(breaker, gateway, "paused")
            _require(not breaker.calls(gateway, 1), "failure pause was lost across SIGKILL")
            _ok(breaker.control("resume"), "resume failure pause after restart")
            breaker.check(gateway, breaker.await_state("paused"), ["failed", "failed", "pending"], once=(0, 1))
            _ok(breaker.control("resume"), "resume next stage after recovery")
            breaker.check(gateway, breaker.await_state("completed"), ["failed", "failed", "succeeded"],
                          once=(0, 1, 2))
            ctx.checkpoint("failure_pause_with_history")

            race = _Rollout(ctx, "cancel-crash", devices=("known", "in-flight", "untouched"))
            window = gateway.delay(race.target(1), 0.9)
            gateway.kill_at(race.target(1), "post_downstream_pre_ack_kill9", ctx.pid)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(race.submit)
                _require(window.entered.wait(5), "crash cancellation never overlapped an install")
                _ok(race.control("cancel"), "accept cancellation before abrupt restart")
                ctx.wait_killed()
                try:
                    pending.result()
                except CandidateHTTPError:
                    pass
            _require(len(gateway.receipts(race.target(1))) == 1 and not race.calls(gateway, 2),
                     "did not kill between in-flight flash and its acknowledgement")
            ctx.restart()
            race.read()
            race.check(gateway, _resume_until(race, "cancelled"), ["succeeded", "succeeded", "cancelled"], once=(0,))
            _ordinary(race.control("resume"), "resume after durable cancellation")
            _unchanged(race, gateway, "cancelled")
            _require(not race.calls(gateway, 2), "restart resurrected cancelled dispatch")
            ctx.checkpoint("cancel_during_unacknowledged_flash")
