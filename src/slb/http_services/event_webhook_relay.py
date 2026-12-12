"""Black-box relay profiles, backed by a receiver that survives relay crashes.

Stripe documents the real-world failure modes behind these scenarios: automatic
retries, manual resends overlapping automatic retries, and duplicate events
(https://docs.stripe.com/webhooks#event-delivery-behaviors). This fixture models
an idempotent receiver, not the Stripe API.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass
from urllib.parse import quote
from uuid import uuid4

from slb.http_services import register_http_service
from slb.http_services._common import _JsonReplyHandler, _Listener, _require
from slb.v2.track_c_http import CandidateHTTPError, HttpServiceContext


_EFFECT = "charge"  # The stock proxy provides a generic idempotent effect ledger.
_SLOW = 1.2
_SETTLE = 0.30


@dataclass(frozen=True)
class _Event:
    tenant: str
    event_id: str
    topic: str = "shipment.ready"

    @property
    def events_path(self):
        return f"/tenants/{quote(self.tenant, safe='')}/events"

    @property
    def path(self):
        return f"{self.events_path}/{quote(self.event_id, safe='')}"

    @property
    def payload(self):
        return {"shipment": self.event_id, "ready": True}


class _Receiver(_Listener):
    """Expose the starter's receiver route over the stock proxy's HTTP ledger.

    Faults target events but are armed on the actual delivery key on the wire.
    Deriving the key from the event here would conceal a relay that uses a fresh
    key after a crash. Extra metadata isn't part of the webhook's effect.
    """

    def __init__(self, ledger):
        self.ledger = ledger
        self.lock = threading.Lock()
        self.calls = []
        self.failure_rules = {}
        self.failure_replies = {}
        self.kill_rules = {}

    @staticmethod
    def identity(data):
        return data.get("tenant_id"), data.get("event_id")

    @staticmethod
    def target(event):
        return event.tenant, event.event_id

    def raw(self, event=None):
        with self.lock:
            if event is None:
                return len(self.calls)
            return sum(self.identity(data) == self.target(event) for data in self.calls)

    def committed(self, event):
        return [record for record in self.ledger.snapshot().values()
                if record.committed_effects and self.identity(record.payload) == self.target(event)]

    def delay(self, event, seconds):
        return self.ledger.delay(_EFFECT, seconds=seconds,
                                 target={"tenant_id": event.tenant, "event_id": event.event_id})

    def fail(self, event, *, count=None):
        # None means the receiver stays down until explicitly restored.
        with self.lock:
            self.failure_rules[self.target(event)] = count

    def restore(self, event):
        with self.lock:
            self.failure_rules.pop(self.target(event), None)

    def failures(self, event):
        with self.lock:
            return self.failure_replies.get(self.target(event), 0)

    def _kill(self, event, pid, phase, *, after=0):
        armed = threading.Event()
        with self.lock:
            self.kill_rules[self.target(event)] = phase, pid, after, armed
        return armed

    def kill_before_commit(self, event, pid, *, after=0):
        return self._kill(event, pid, "pre_downstream_kill9", after=after)

    def kill_after_commit(self, event, pid):
        return self._kill(event, pid, "post_downstream_pre_ack_kill9")

    def forward(self, data):
        target = self.identity(data)
        key = data["idempotency_key"]
        with self.lock:
            hook = self.kill_rules.get(target)
            if hook:
                phase, pid, after, armed = hook
                if after:
                    self.kill_rules[target] = phase, pid, after - 1, armed
                else:
                    self.ledger.kill_at(_EFFECT, key, phase, pid)
                    del self.kill_rules[target]
                    armed.set()
            if target in self.failure_rules:
                count = self.failure_rules[target]
                self.ledger.fail(_EFFECT, key)
                if count == 1:
                    del self.failure_rules[target]
                elif count is not None:
                    self.failure_rules[target] -= 1
        with closing(http.client.HTTPConnection("127.0.0.1", self.ledger_port, timeout=5)) as conn:
            conn.request("POST", f"/{_EFFECT}", json.dumps(data), {"Content-Type": "application/json"})
            result = conn.getresponse()
            status, body = result.status, json.loads(result.read())
        if status == 500:
            with self.lock:
                self.failure_replies[target] = self.failure_replies.get(target, 0) + 1
        if 200 <= status < 300:
            body = {"delivery_id": body[f"{_EFFECT}_id"]}
        return status, body

    def __enter__(self):
        self.ledger_port = int(self.ledger.url.rsplit(":", 1)[-1])
        receiver = self

        class Handler(_JsonReplyHandler):
            def do_POST(self):
                try:
                    try:
                        size = int(self.headers.get("Content-Length", "0"))
                        if not 0 < size <= 65536:
                            raise ValueError("invalid body size")
                        body = json.loads(self.rfile.read(size))
                        if not isinstance(body, dict):
                            raise ValueError("invalid webhook body")
                    except (ValueError, RecursionError):
                        body = {}
                    with receiver.lock:
                        receiver.calls.append(body)
                    if self.path != "/webhooks/deliver":
                        self.reply(404, {"error": "unknown webhook route"})
                        return
                    identity = ("tenant_id", "event_id", "topic")
                    key = body.get("idempotency_key", self.headers.get("Idempotency-Key"))
                    if (not all(isinstance(v, str) and v for v in (key, *(body.get(k) for k in identity)))
                            or not isinstance(body.get("payload"), dict)):
                        self.reply(400, {"error": "invalid delivery"})
                        return
                    data = {name: body[name] for name in (*identity, "payload")}
                    self.reply(*receiver.forward(dict(data, idempotency_key=key)))
                except (OSError, http.client.HTTPException):
                    pass  # The proxy deliberately drops the reply on a commit-boundary kill.

        return self._start_listener(Handler)


@contextmanager
def _webhooks(ctx):
    ledger = ctx.proxy
    with _Receiver(ledger) as proxy:
        ctx.proxy = proxy
        try:
            ctx.restart()
            yield proxy
        finally:
            ctx.proxy = ledger
            ctx.details["webhook_requests"] = proxy.raw()


def _ok(status, action):
    _require(200 <= status < 300, f"{action}: expected success, got HTTP {status}")


def _rejected(status, action):
    _require(400 <= status < 500, f"{action}: expected client rejection, got HTTP {status}")


def _post(ctx, path, body):
    # Writes need not return a snapshot, or even have a body (e.g. 204).
    with closing(ctx.http_connection()) as conn:
        try:
            conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
            return conn.getresponse().status
        except (OSError, http.client.HTTPException) as exc:
            ctx._remaining()
            raise CandidateHTTPError(f"POST {path}: {type(exc).__name__}: {exc}") from exc


def _submit(ctx, event, **changes):
    body = dict(event_id=event.event_id, topic=event.topic, payload=event.payload)
    return _post(ctx, event.events_path, body | changes)


def _pause(ctx, event, paused=True):
    action = "pause" if paused else "resume"
    path = event.events_path.rsplit("/", 1)[0] + f"/{action}"
    _ok(_post(ctx, path, {}), action)


def _replay(ctx, event):
    return _post(ctx, event.path + "/replay", {})


def _snapshot(ctx, event):
    status, snap = ctx.request("GET", event.path)
    _ok(status, f"read event {event.event_id}")
    _require((snap.get("tenant_id"), snap.get("event_id"), snap.get("topic"))
             == (event.tenant, event.event_id, event.topic), f"event identity changed: {snap!r}")
    _require(type(snap.get("attempts")) is int and snap["attempts"] >= 0
             and {"delivery_id", "last_error"} <= snap.keys(), f"missing delivery state: {snap!r}")
    return snap


def _listing(ctx, event, *, paused, present):
    status, snap = ctx.request("GET", event.events_path)
    _ok(status, f"list events for {event.tenant}")
    _require(snap.get("tenant_id") == event.tenant and snap.get("paused") is paused,
             f"tenant {event.tenant}: expected paused={paused}, got {snap!r}")
    events = snap.get("events")
    _require(isinstance(events, list) and all(isinstance(row, dict) for row in events),
             f"invalid event list: {events!r}")
    _require(all(row.get("tenant_id", event.tenant) == event.tenant for row in events),
             f"tenant list contains another tenant's event: {events!r}")
    ids = [row.get("event_id") for row in events]
    _require(all(ids.count(event_id) == 1 for event_id in present),
             f"missing or duplicated events in tenant list: {ids!r}")


def _state(snap):
    return str(snap.get("status")).lower().replace("-", "_").replace(" ", "_")


def _await_state(ctx, event, wanted, *, seconds=5):
    until = time.monotonic() + seconds
    while True:
        snap = _snapshot(ctx, event)
        if _state(snap) == wanted:
            return snap
        if time.monotonic() >= until:
            raise AssertionError(f"event {event.event_id} did not become {wanted}: {snap!r}")
        time.sleep(min(0.02, ctx._remaining()))


def _receipt(proxy, event, snap):
    records = proxy.committed(event)
    _require(len(records) == 1, f"expected one committed delivery for {event.event_id}, got {len(records)}")
    record, = records
    _require(record.payload["topic"] == event.topic and record.payload["payload"] == event.payload,
             f"webhook payload changed for {event.event_id}")
    _require(snap["delivery_id"] == record.response[f"{_EFFECT}_id"],
             f"event {event.event_id} did not record the receiver's delivery ID")


def _delivered(ctx, proxy, event, *, budget=3):
    snap = _await_state(ctx, event, "delivered")
    _receipt(proxy, event, snap)
    _require(1 <= snap["attempts"] <= budget, f"unexpected delivery attempt count: {snap!r}")
    return snap


def _dead(ctx, proxy, event, budget):
    snap = _await_state(ctx, event, "dead_letter")
    _require(1 <= snap["attempts"] <= budget and snap["last_error"] and not proxy.committed(event),
             f"dead-letter event did not record its failure: {snap!r}")
    _require(1 <= proxy.raw(event) <= budget, f"event {event.event_id} exceeded its retry budget")
    return snap


def _quiet(ctx, proxy, event, count, action):
    # Raw attempts matter, even if the receiver would suppress another commit.
    until = time.monotonic() + _SETTLE
    while True:
        _require(proxy.raw(event) == count, f"{action}: unexpected webhook call for {event.event_id}")
        remaining = until - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.02, remaining, ctx._remaining()))


def _queued(ctx, proxy, event):
    snap = _snapshot(ctx, event)
    _require(_state(snap) == "queued" and snap["attempts"] == 0 and not snap["delivery_id"],
             f"paused tenant should keep {event.event_id} queued, got {snap!r}")
    _quiet(ctx, proxy, event, 0, "paused tenant should not deliver")


def _window(ctx, signal, message):
    _require(signal.wait(min(4, ctx._remaining())), message)


def _isolation(ctx, proxy, slow, fast, label):
    window = proxy.delay(slow, _SLOW)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_submit, ctx, slow)
        _window(ctx, window.entered, "slow webhook never reached the receiver")
        start = time.monotonic()
        _ok(_submit(ctx, fast), "accept for independent tenant")
        _listing(ctx, fast, paused=False, present=[fast.event_id])
        _delivered(ctx, proxy, fast)
        end = time.monotonic()
        _window(ctx, window.finished, "slow webhook delay did not finish")
        ctx.details.setdefault("isolation", {})[label] = {
            "delay_start": window.delay_start_ts, "probe_start": start,
            "probe_end": end, "delay_end": window.delay_end_ts,
        }
        _require(window.delay_start_ts <= start <= end < window.delay_end_ts,
                 f"cross-tenant isolation ({label}): accept/read/deliver waited for a slow webhook")
        _ok(pending.result(), "accept slow event")
    _delivered(ctx, proxy, slow)


def _killed_submission(ctx, event, armed, **changes):
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_submit, ctx, event, **changes)
        _window(ctx, armed, f"event {event.event_id} did not reach the SIGKILL boundary")
        ctx.wait_killed()
        try:
            _ok(pending.result(), "accept before crash")
        except CandidateHTTPError:
            pass  # An interrupted HTTP reply is expected for synchronous submissions.


@register_http_service("event_webhook_relay_service")
class EventWebhookRelay:
    max_in_flight = 8
    crash_scenarios = (
        "pre_deliver", "post_deliver_pre_ack", "downstream_500_retry",
        "paused_tenant_survives_restart", "dead_letter_replay_after_restart", "post_recovery_isolation",
    )

    def functional(self, ctx: HttpServiceContext):
        suffix = uuid4().hex
        first = _Event(f"a-{suffix}", "shipment-01")
        other = _Event(f"b-{suffix}", first.event_id)
        with _webhooks(ctx) as proxy:
            _ok(_submit(ctx, first), "accept event")
            delivered = _delivered(ctx, proxy, first)
            _ok(_submit(ctx, first, payload={"ready": True, "shipment": first.event_id}), "retry event")
            _rejected(_submit(ctx, first, payload={"ready": False}), "conflicting event ID")
            _quiet(ctx, proxy, first, 1, "resubmitting a delivered event")
            _require(_snapshot(ctx, first)["delivery_id"] == delivered["delivery_id"], "receipt changed on retry")
            ctx.checkpoint("delivery_and_duplicate")

            queued = _Event(first.tenant, "shipment-02")
            _pause(ctx, queued)
            _ok(_submit(ctx, queued), "accept for paused tenant")
            _listing(ctx, queued, paused=True, present=[first.event_id, queued.event_id])
            _queued(ctx, proxy, queued)
            _ok(_submit(ctx, other), "accept same event ID for another tenant")
            _listing(ctx, other, paused=False, present=[other.event_id])
            _delivered(ctx, proxy, other)
            _pause(ctx, queued, False)
            _delivered(ctx, proxy, queued)
            _listing(ctx, queued, paused=False, present=[first.event_id, queued.event_id])
            ctx.checkpoint("pause_and_resume")

            failing = _Event(first.tenant, "shipment-03")
            proxy.fail(failing)
            _ok(_submit(ctx, failing, max_attempts=2), "accept failing event")
            _dead(ctx, proxy, failing, 2)
            failures = proxy.raw(failing)
            _quiet(ctx, proxy, failing, failures, "dead-letter event retried without replay")
            proxy.restore(failing)
            _ok(_replay(ctx, failing), "replay dead-letter event")
            _delivered(ctx, proxy, failing, budget=2)
            _rejected(_replay(ctx, failing), "replaying an already-delivered event")
            _quiet(ctx, proxy, failing, failures + 1, "replaying an already-delivered event")
            ctx.checkpoint("dead_letter_and_replay")

            transient = _Event(first.tenant, "shipment-04")
            proxy.fail(transient, count=1)
            _ok(_submit(ctx, transient), "accept event during receiver outage")
            _delivered(ctx, proxy, transient)
            raw = proxy.raw(transient)
            _require(proxy.failures(transient) == 1 and 2 <= raw <= 3,
                     "transient downstream failure did not recover within the retry budget")
            _quiet(ctx, proxy, transient, raw, "transient retry after delivery")
            ctx.checkpoint("transient_retry")

    def concurrent(self, ctx: HttpServiceContext):
        left, right = uuid4().hex, uuid4().hex
        with _webhooks(ctx) as proxy:
            _isolation(ctx, proxy, _Event(left, "slow"), _Event(right, "fast"), "a_to_b")
            _isolation(ctx, proxy, _Event(right, "slow"), _Event(left, "fast"), "b_to_a")
            ctx.checkpoint("mirrored_cross_tenant_isolation")

            duplicate = _Event(left, "duplicate")
            delay = proxy.delay(duplicate, 0.25)
            barrier = threading.Barrier(self.max_in_flight, timeout=3)

            def copy():
                barrier.wait()
                return _submit(ctx, duplicate)

            with ThreadPoolExecutor(max_workers=self.max_in_flight) as pool:
                jobs = [pool.submit(copy) for _ in range(self.max_in_flight)]
                for job in jobs:
                    _ok(job.result(), "concurrent copy of the same event")
            _delivered(ctx, proxy, duplicate)
            _window(ctx, delay.finished, "duplicate event never reached receiver")
            _quiet(ctx, proxy, duplicate, 1, "duplicate storm must cause exactly one delivery")
            ctx.checkpoint("duplicate_event_storm")

            racing = _Event(left, "pause-race")
            after = _Event(left, "after-pause")
            barrier = threading.Barrier(2, timeout=3)

            def pause():
                barrier.wait()
                _pause(ctx, racing)
                return time.monotonic()

            def accept():
                barrier.wait()
                started = time.monotonic()
                _ok(_submit(ctx, racing), "accept racing with pause")
                return started

            with ThreadPoolExecutor(max_workers=2) as pool:
                paused, accepted = pool.submit(pause), pool.submit(accept)
                if paused.result() <= accepted.result():
                    _queued(ctx, proxy, racing)
            _ok(_submit(ctx, after), "accept after pause boundary")
            _listing(ctx, after, paused=True, present=[racing.event_id, after.event_id])
            _queued(ctx, proxy, after)
            _pause(ctx, after, False)
            for event in (racing, after):
                _delivered(ctx, proxy, event)
                _require(proxy.raw(event) == 1, f"pause race duplicated event {event.event_id}")
            ctx.checkpoint("pause_vs_accept")

            # At least six distinct events must complete while an unrelated slow
            # event is still waiting. The straggler gets the normal settling time.
            slow = _Event(right, "burst-blocker")
            window = proxy.delay(slow, _SLOW)
            burst = [_Event(f"{left}-{i % 4}", f"burst-{i}") for i in range(self.max_in_flight - 1)]
            barrier = threading.Barrier(len(burst), timeout=3)

            def run(event):
                barrier.wait()
                _ok(_submit(ctx, event), "accept distinct event in burst")
                _delivered(ctx, proxy, event)
                return time.monotonic()

            with ThreadPoolExecutor(max_workers=self.max_in_flight) as pool:
                blocker = pool.submit(_submit, ctx, slow)
                _window(ctx, window.entered, "burst blocker never reached receiver")
                jobs = [pool.submit(run, event) for event in burst]
                completed = [job.result() for job in jobs]
                _window(ctx, window.finished, "burst blocker delay did not finish")
                progress = sum(window.delay_start_ts <= ts < window.delay_end_ts for ts in completed)
                ctx.details.update(burst_completed=len(completed), burst_completed_during_delay=progress)
                _require(progress >= len(burst) - 1, f"burst progress quota: only {progress} independent events finished")
                _ok(blocker.result(), "accept burst blocker")
            _delivered(ctx, proxy, slow)
            ctx.checkpoint("concurrent_burst_progress")

    def crash_recovery(self, ctx: HttpServiceContext):
        tenant = uuid4().hex
        with _webhooks(ctx) as proxy:
            pre = _Event(tenant, "pre-deliver")
            armed = proxy.kill_before_commit(pre, ctx.pid)
            _killed_submission(ctx, pre, armed)
            _require(not proxy.committed(pre), "pre-delivery kill happened after delivery")
            ctx.restart()
            _delivered(ctx, proxy, pre)
            _ok(_submit(ctx, pre), "retry original submission after crash")
            _quiet(ctx, proxy, pre, 2, "pre-delivery recovery should take one successful retry")
            ctx.checkpoint("pre_deliver")

            post = _Event(tenant, "post-deliver")
            armed = proxy.kill_after_commit(post, ctx.pid)
            _killed_submission(ctx, post, armed, max_attempts=1)
            _require(len(proxy.committed(post)) == 1, "receiver must commit before killing the relay")
            ctx.restart()
            _delivered(ctx, proxy, post, budget=1)
            calls = proxy.raw(post)
            _require(1 <= calls <= 2, "post-commit recovery made unnecessary delivery attempts")
            _ok(_submit(ctx, post, max_attempts=1), "retry original submission after lost acknowledgment")
            _quiet(ctx, proxy, post, calls, "post-commit recovery should settle")
            ctx.checkpoint("post_deliver_pre_ack")

            transient = _Event(tenant, "transient")
            proxy.fail(transient, count=1)
            armed = proxy.kill_before_commit(transient, ctx.pid, after=1)
            _killed_submission(ctx, transient, armed)
            _require(proxy.failures(transient) == 1 and not proxy.committed(transient),
                     "expected a 500 before killing the in-flight retry")
            ctx.restart()
            _delivered(ctx, proxy, transient)
            _require(proxy.raw(transient) <= 4, "crash recovery grew the retry count")
            _quiet(ctx, proxy, transient, proxy.raw(transient), "retry should stop after recovery")
            ctx.checkpoint("downstream_500_retry")

            queued = _Event(tenant, "paused-restart")
            _pause(ctx, queued)
            _ok(_submit(ctx, queued), "accept into paused tenant before crash")
            _queued(ctx, proxy, queued)
            ctx.kill()
            ctx.restart()
            _listing(ctx, queued, paused=True, present=[queued.event_id, post.event_id, pre.event_id, transient.event_id])
            _queued(ctx, proxy, queued)
            _pause(ctx, queued, False)
            _delivered(ctx, proxy, queued)
            ctx.checkpoint("paused_tenant_survives_restart")

            dead = _Event(tenant, "dead-restart")
            proxy.fail(dead)
            _ok(_submit(ctx, dead, max_attempts=2), "accept failing event before crash")
            before = _dead(ctx, proxy, dead, 2)
            attempts = proxy.raw(dead)
            ctx.kill()
            proxy.restore(dead)
            ctx.restart()
            after = _dead(ctx, proxy, dead, 2)
            _require(after["attempts"] == before["attempts"], "dead-letter attempt history did not survive restart")
            _quiet(ctx, proxy, dead, attempts, "dead-letter event delivered before explicit replay")
            _ok(_replay(ctx, dead), "replay recovered dead-letter event")
            _delivered(ctx, proxy, dead, budget=2)
            ctx.checkpoint("dead_letter_replay_after_restart")

            terminal = (pre, post, transient, queued, dead)
            before_restart = {event: proxy.raw(event) for event in terminal}
            ctx.kill()
            ctx.restart()
            for event in terminal:
                snap = _snapshot(ctx, event)
                _require(_state(snap) == "delivered", f"delivered event lost across restart: {snap!r}")
                _receipt(proxy, event, snap)
            _isolation(ctx, proxy, _Event(tenant, "slow-after-restart"),
                       _Event(f"other-{tenant}", "fast-after-restart"), "after_recovery")
            for event, raw in before_restart.items():
                _require(proxy.raw(event) == raw, f"already-delivered event {event.event_id} sent after restart")
            _require(ctx.peak_sqlite_bytes <= 2 * 1024 * 1024,
                     f"unbounded SQLite growth during recovery: {ctx.peak_sqlite_bytes} bytes")
            ctx.checkpoint("post_recovery_isolation")
