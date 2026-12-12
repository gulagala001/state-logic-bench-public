"""Black-box profiles for order fulfillment.

The stock/payment/shipping workflow follows the order example in AWS's Saga
orchestration pattern (https://docs.aws.amazon.com/prescriptive-guidance/latest/
cloud-design-patterns/saga-orchestration.html). Failures can happen between a gateway commit
and the service's record of it, and during the compensating workflow itself.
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


_ROUTES = {
    "/inventory/reserve": "reserve",
    "/payments/charge": "charge",
    "/shipping/dispatch": "dispatch",
    "/payments/refund": "refund",
    "/inventory/release": "release",
}
_STEPS = ("reserve", "charge", "dispatch", "refund", "release")
_FIELDS = {
    step: ("order_id", "amount_cents") if step in {"charge", "refund"} else ("order_id", "sku", "qty")
    for step in _STEPS
}


class _Gateway(_Listener):
    """Translate business HTTP routes to the shared proxy's ledger and faults.

    At this gateway the operation and order ID identify a single effect. No
    candidate-supplied idempotency header, key format, or fault hooks are needed.
    """

    def __init__(self, proxy):
        self.proxy = proxy
        self._permanent = set()
        self._fault_lock = threading.Lock()
        self._unavailable_replied = set()
        self._requests = 0

    @property
    def raw_calls(self):
        # Also count malformed or out-of-order requests rejected by the adapter.
        with self._fault_lock:
            return self._requests

    @staticmethod
    def _slot(step, order_id):
        effect = "refund" if step in {"refund", "release"} else "charge"
        return effect, f"{step}:{order_id}"

    def stats(self, step, order_id):
        return self.proxy.stats(*self._slot(step, order_id))

    def delay(self, step, order_id, seconds):
        return self.proxy.delay(*self._slot(step, order_id), seconds=seconds)

    def fail(self, step, order_id, *, count=1, permanent=False):
        with self._fault_lock:
            if permanent:
                self._permanent.add((step, order_id))
            self.proxy.fail(*self._slot(step, order_id), count=10**9 if permanent else count)

    def unavailable_replied(self, step, order_id):
        with self._fault_lock:
            return (step, order_id) in self._unavailable_replied

    def kill_at(self, step, order_id, phase, pid):
        self.proxy.kill_at(*self._slot(step, order_id), phase, pid)

    def __enter__(self):
        fixture = self
        port = int(self.proxy.url.rsplit(":", 1)[1])

        class Handler(_JsonReplyHandler):
            def do_POST(self):
                with fixture._fault_lock:
                    fixture._requests += 1
                step = _ROUTES.get(self.path)
                try:
                    if step is None:
                        self.reply(404, {"error": "unknown gateway route"})
                        return
                    try:
                        size = int(self.headers.get("Content-Length", "0"))
                        if not 0 < size <= 65_536:
                            raise ValueError
                        data = json.loads(self.rfile.read(size))
                        body = {key: data[key] for key in _FIELDS[step]}
                        if not isinstance(data, dict) or not all(
                            isinstance(value, str) and value if key in {"order_id", "sku"}
                            else type(value) is int and value > 0
                            for key, value in body.items()
                        ):
                            raise ValueError
                    except (KeyError, TypeError, ValueError, RecursionError):
                        self.reply(400, {"error": "invalid gateway payload"})
                        return

                    order_id = body["order_id"]
                    # A later forward step cannot precede the earlier effect.
                    # Treat refunds and releases as independent reversals, not
                    # as a requirement about how the service schedules them.
                    prior = {"charge": "reserve", "dispatch": "charge",
                             "refund": "charge", "release": "reserve"}.get(step)
                    if prior and not fixture.stats(prior, order_id).committed_effects:
                        self.reply(409, {"error": f"no {prior} to proceed from"})
                        return
                    effect, key = fixture._slot(step, order_id)
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request("POST", f"/{effect}", json.dumps(body | {"idempotency_key": key}),
                                     {"Content-Type": "application/json"})
                        response = conn.getresponse()
                        status, receipt = response.status, json.loads(response.read())
                    finally:
                        conn.close()
                    if 200 <= status < 300:
                        self.reply(status, {f"{step}_id": receipt[f"{effect}_id"]})
                    elif status == 500:
                        with fixture._fault_lock:
                            permanent = (step, order_id) in fixture._permanent
                        if permanent:
                            self.reply(422, {"error": f"{step} definitively rejected"})
                        else:
                            self.reply(status, receipt)
                            with fixture._fault_lock:
                                fixture._unavailable_replied.add((step, order_id))
                    else:
                        self.reply(status, receipt)
                except (OSError, http.client.HTTPException):
                    # Preserve a dropped response, including a crash hook.
                    self.close_connection = True

        return self._start_listener(Handler)


def _gateway(ctx):
    return _restart_with_listener(ctx, _Gateway)


def _success(status, action):
    _require(200 <= status < 300, f"{action}: expected success, got HTTP {status}")


def _client_error(status, action):
    _require(400 <= status < 500, f"{action}: expected client rejection, got HTTP {status}")


def _ordinary(status, action):
    _require(200 <= status < 300 or 400 <= status < 500,
             f"{action}: expected success or client rejection, got HTTP {status}")


def _post(ctx, path, body):
    # Mutations can acknowledge with no JSON (for example, a 204); read the
    # actual order snapshot separately. Use the context's normal socket budget.
    conn = ctx.http_connection()
    try:
        conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        return conn.getresponse().status
    except (OSError, http.client.HTTPException) as exc:
        ctx._remaining()
        raise CandidateHTTPError(f"POST {path}: {type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()


def _label(value):
    name = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    for canonical, aliases in {
        "fulfilled": {"completed", "complete", "done", "shipped", "dispatched", "success", "succeeded"},
        "cancelled": {"canceled", "cancellation"},
        "failed": {"failure", "error", "rolled_back", "compensated", "rejected"},
    }.items():
        if name == canonical or name in aliases:
            return canonical
    return name


def _until(ctx, probe, message, *, deadline=None):
    limit = time.monotonic() + 3 if deadline is None else deadline
    while True:
        result = probe()
        if result:
            return result
        _require(time.monotonic() < limit, message)
        time.sleep(min(0.025, ctx._remaining()))


class _Order:
    def __init__(self, ctx, label, *, sku="BOOK-42", qty=2, amount_cents=2398):
        self.ctx = ctx
        self.id = f"{label}-{uuid4().hex[:12]}"
        self.path = f"/orders/{quote(self.id, safe='')}"
        self.body = dict(order_id=self.id, sku=sku, qty=qty, amount_cents=amount_cents)

    def submit(self, **changes):
        return _post(self.ctx, "/orders", self.body | changes)

    def cancel(self):
        return _post(self.ctx, f"{self.path}/cancel", {})

    def read(self):
        status, row = self.ctx.request("GET", self.path)
        _success(status, f"read order {self.id}")
        _require(all(row.get(k) == v for k, v in self.body.items()), f"order fields changed: {row!r}")
        _require(isinstance(row.get("status"), str) and row["status"]
                 and isinstance(row.get("steps"), dict) and set(_STEPS) <= row["steps"].keys(),
                 f"not an order snapshot: {row!r}")
        return row

    def await_state(self, *expected, deadline=None):
        def reached():
            row = self.read()
            return row if _label(row["status"]) in expected else None

        return _until(self.ctx, reached, f"{self.id} did not reach {expected}", deadline=deadline)

    def stats(self, gateway, step):
        return gateway.stats(step, self.id)

    def check_effects(self, gateway, committed, *, once=(), row=None):
        for step in _STEPS:
            stats = self.stats(gateway, step)
            expected = int(step in committed)
            _require(stats.committed_effects == expected,
                     f"{self.id}: expected {expected} committed {step}, observed {stats!r}")
            if step in once:
                _require(stats.raw_calls == 1,
                         f"{self.id}: {step} should be called exactly once, observed {stats.raw_calls}")
            if stats.raw_calls:
                _require(all(stats.payload.get(k) == self.body[k] for k in _FIELDS[step]),
                         f"{self.id}: wrong {step} payload: {stats.payload!r}")
            if row is not None and type(row["steps"][step]) is bool:
                _require(row["steps"][step] == bool(expected), f"{self.id}: incorrect {step} history: {row!r}")

    def fulfilled(self, gateway, *, once=(), deadline=None):
        row = self.await_state("fulfilled", deadline=deadline)
        self.check_effects(gateway, {"reserve", "charge", "dispatch"}, once=once, row=row)
        return row


def _submit_fulfilled(order, gateway):
    _success(order.submit(), f"submit {order.id}")
    return order.fulfilled(gateway, once=("reserve", "charge", "dispatch"))


def _replay_no_calls(order, gateway, state):
    before = gateway.raw_calls
    status = order.submit()
    if state == "fulfilled":
        _success(status, "identical retry of fulfilled order")
    else:
        _ordinary(status, f"identical retry of {state} order")
    _require(_label(order.read()["status"]) == state, f"replay changed a {state} order")
    _require(gateway.raw_calls == before, f"replay of {state} order reached the gateway")


def _recover_payment(order, gateway):
    def attempt():
        status = order.submit()
        _require(200 <= status < 300 or 500 <= status < 600,
                 f"valid retry after payment outage was rejected: HTTP {status}")
        return _label(order.read()["status"]) == "fulfilled"

    _until(order.ctx, attempt, "payment did not recover when the gateway became available")
    order.fulfilled(gateway, once=("reserve", "dispatch"))
    _require(order.stats(gateway, "charge").raw_calls >= 2, "the payment fault was not retried")


def _isolation(ctx, gateway, left, right, slow_step, label):
    slow = _Order(ctx, "slow", sku=left.body["sku"])
    fast = _Order(ctx, "fast", sku=right.body["sku"], qty=3, amount_cents=4197)
    seconds = 1.35
    window = gateway.delay(slow_step, slow.id, seconds)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(slow.submit)
        _require(window.entered.wait(5), f"slow order did not reach {slow_step}")
        started = time.monotonic()
        right.read()
        read_at = time.monotonic()
        _success(fast.submit(), "unrelated order submission")
        try:
            fast.fulfilled(gateway, once=("reserve", "charge", "dispatch"),
                           deadline=window.delay_start_ts + seconds)
        except AssertionError as exc:
            raise AssertionError(f"cross-order isolation failed ({label}): {exc}") from exc
        fulfilled_at = time.monotonic()
        _success(pending.result(), "slow order submission")
        _require(window.finished.wait(5), f"slow {slow_step} did not finish")
    _require(window.delay_start_ts <= started <= read_at <= fulfilled_at < window.delay_end_ts,
             f"cross-order isolation failed ({label}): unrelated read/work did not finish during slow {slow_step}")
    slow.fulfilled(gateway, once=("reserve", "charge", "dispatch"))
    ctx.details.setdefault("isolation", {})[label] = {
        "read_seconds": round(read_at - started, 4),
        "read_and_completion_seconds": round(fulfilled_at - started, 4),
        "slow_step": slow_step,
        "delay_seconds": round(window.delay_end_ts - window.delay_start_ts, 4),
    }


def _race(orders):
    barrier = threading.Barrier(len(orders))

    def submit(order):
        barrier.wait(timeout=2)
        return order.submit()

    with ThreadPoolExecutor(max_workers=len(orders)) as pool:
        return list(pool.map(submit, orders))


def _kill_on(ctx, gateway, order, step, phase="pre_downstream_kill9"):
    gateway.kill_at(step, order.id, phase, ctx.pid)
    try:
        status = order.submit()
        _require(200 <= status < 300 or 400 <= status < 600, f"unexpected HTTP {status} before crash")
    except CandidateHTTPError:
        pass  # A synchronous submit is cut off; async acceptance works as well.
    ctx.wait_killed()
    _require(order.stats(gateway, step).raw_calls == 1, f"did not reach the {step} crash boundary")


@register_http_service("order_fulfillment_saga_service")
class OrderFulfillmentSagaService:
    max_in_flight = 8
    crash_scenarios = (
        "pre_reserve", "after_reserve_before_charge", "after_charge_before_dispatch",
        "transient_500_retry", "post_fulfilled_replay", "post_recovery_isolation",
    )

    def functional(self, ctx: HttpServiceContext) -> None:
        with _gateway(ctx) as gateway:
            status, health = ctx.request("GET", "/health")
            _success(status, "health")
            _require(health.get("status") == "ok", f"bad health response: {health!r}")
            normal = _Order(ctx, "checkout")
            _submit_fulfilled(normal, gateway)
            _replay_no_calls(normal, gateway, "fulfilled")
            calls = gateway.raw_calls
            for patch in ({"sku": "DIFFERENT-42"}, {"qty": 4}, {"amount_cents": 7799}):
                _client_error(normal.submit(**patch), "reusing an order ID for a different purchase")
            _ordinary(normal.cancel(), "cancel after shipping")
            normal.fulfilled(gateway)
            missing = _Order(ctx, "missing")
            _client_error(ctx.request("GET", missing.path)[0], "read unknown order")
            _client_error(missing.cancel(), "cancel unknown order")
            _client_error(missing.submit(qty=0), "submit invalid quantity")
            _require(gateway.raw_calls == calls, "conflict, invalid action or shipped cancellation caused effects")
            ctx.checkpoint("fulfillment_and_replay")

            retry = _Order(ctx, "payment-retry")
            gateway.fail("charge", retry.id)
            _recover_payment(retry, gateway)
            _replay_no_calls(retry, gateway, "fulfilled")
            ctx.checkpoint("transient_payment_retry")

            unpaid = _Order(ctx, "unpayable")
            gateway.fail("charge", unpaid.id, permanent=True)
            unpaid.submit()
            row = unpaid.await_state("failed", "cancelled")
            unpaid.check_effects(gateway, {"reserve", "release"}, row=row)
            _require(unpaid.stats(gateway, "charge").raw_calls > 0, "payment was never attempted")

            unshippable = _Order(ctx, "unshippable")
            gateway.fail("dispatch", unshippable.id, permanent=True)
            unshippable.submit()
            row = unshippable.await_state("failed", "cancelled")
            unshippable.check_effects(gateway, {"reserve", "charge", "refund", "release"}, row=row)
            _require(unshippable.stats(gateway, "dispatch").raw_calls > 0, "shipping was never attempted")
            _replay_no_calls(unshippable, gateway, _label(row["status"]))
            ctx.checkpoint("permanent_failure_compensation")

            cancelled = _Order(ctx, "cancel-before-shipping")
            gateway.fail("dispatch", cancelled.id, count=10**9)
            cancelled.submit()
            _until(ctx, lambda: gateway.unavailable_replied("dispatch", cancelled.id),
                   "shipping never encountered the outage")
            _success(cancelled.cancel(), "cancel an order that hasn't shipped")
            row = cancelled.await_state("cancelled")
            cancelled.check_effects(gateway, {"reserve", "charge", "refund", "release"}, row=row)
            _replay_no_calls(cancelled, gateway, "cancelled")
            calls = gateway.raw_calls
            _ordinary(cancelled.cancel(), "repeat cancellation")
            _require(gateway.raw_calls == calls, "repeated cancellation reached the gateway")
            ctx.checkpoint("pre_shipment_cancellation")

    def concurrent(self, ctx: HttpServiceContext) -> None:
        with _gateway(ctx) as gateway:
            left = _Order(ctx, "existing-a", sku="SKU-A")
            right = _Order(ctx, "existing-b", sku="SKU-B")
            _submit_fulfilled(left, gateway)
            _submit_fulfilled(right, gateway)
            _isolation(ctx, gateway, left, right, "charge", "a_to_b")
            _isolation(ctx, gateway, right, left, "dispatch", "b_to_a")
            ctx.checkpoint("mirrored_cross_order_isolation")

            shared = _Order(ctx, "duplicate-storm")
            gateway.delay("charge", shared.id, 0.35)
            before = gateway.proxy.committed_effects
            statuses = _race([shared] * self.max_in_flight)
            for status in statuses:
                _ordinary(status, "identical concurrent submit")
            _require(any(200 <= status < 300 for status in statuses), "all duplicate submissions were rejected")
            shared.fulfilled(gateway, once=("reserve", "charge", "dispatch"))
            _require(gateway.proxy.committed_effects == before + 3, "duplicate storm caused extra effects")
            ctx.checkpoint("concurrent_duplicate_storm")

            contested = _Order(ctx, "cancel-race")
            window = gateway.delay("charge", contested.id, 0.8)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(contested.submit)
                _require(window.entered.wait(5), "cancel race never reached payment")
                _ordinary(contested.cancel(), "cancel during payment")
                _ordinary(pending.result(), "checkout racing with cancellation")
                _require(window.finished.wait(5), "delayed payment did not finish")
            _until(ctx, lambda: contested.stats(gateway, "charge").committed_effects,
                   "delayed payment never committed")
            row = contested.await_state("fulfilled", "cancelled")
            state = _label(row["status"])
            expected = ({"reserve", "charge", "dispatch"} if state == "fulfilled"
                        else {"reserve", "charge", "refund", "release"})
            # A late payment reply must not pollute an already terminal order.
            deadline = time.monotonic() + 0.2
            while True:
                _require(_label(row["status"]) == state, "late payment changed terminal order status")
                contested.check_effects(gateway, expected, row=row)
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
                row = contested.read()
            ctx.checkpoint("cancel_vs_payment_race")

            burst = [_Order(ctx, f"burst-{i}", sku=f"BURST-{i}") for i in range(self.max_in_flight)]
            windows = {order.id: gateway.delay("dispatch", order.id, 0.25) for order in burst}
            statuses = _race(burst)
            remaining = []
            for order, status in zip(burst, statuses):
                _ordinary(status, "distinct order during burst")
                if 200 <= status < 300:
                    remaining.append(order)
            progressed = []
            deadline = time.monotonic() + 6
            while remaining and time.monotonic() < deadline:
                for order in remaining[:]:
                    row = order.read()
                    if _label(row["status"]) == "fulfilled":
                        order.check_effects(gateway, {"reserve", "charge", "dispatch"}, row=row)
                        progressed.append(order)
                        remaining.remove(order)
                if remaining:
                    time.sleep(0.02)
            ctx.details["burst_completed"] = len(progressed)
            _require(len(progressed) >= 7, f"only {len(progressed)} distinct orders progressed during the burst")
            delays = [windows[order.id] for order in progressed]
            _require(all(delay.finished.is_set() for delay in delays), "burst completed without the delayed dispatches")
            _require(any(a.delay_start_ts < b.delay_start_ts < a.delay_end_ts for a in delays for b in delays),
                     "distinct orders did not overlap in the burst")
            ctx.checkpoint("concurrent_progress_burst")

    def crash_recovery(self, ctx: HttpServiceContext) -> None:
        with _gateway(ctx) as gateway:
            for name, step, known in (
                ("pre_reserve", "reserve", ()),
                ("after_reserve_before_charge", "charge", ("reserve",)),
                ("after_charge_before_dispatch", "dispatch", ("reserve", "charge")),
            ):
                order = _Order(ctx, name)
                _kill_on(ctx, gateway, order, step)
                order.check_effects(gateway, set(known), once=known)
                ctx.restart()
                row = order.read()  # Accepted history must be visible before resubmission.
                _require(all(row["steps"][action] is not False for action in known),
                         f"{order.id}: restart lost an acknowledged step: {row!r}")
                _success(order.submit(), f"resume order after {name}")
                order.fulfilled(gateway, once=known)
                _replay_no_calls(order, gateway, "fulfilled")
                ctx.checkpoint(name)

            retry = _Order(ctx, "payment-crash", sku="SKU-A")
            gateway.fail("charge", retry.id, count=10**9)
            retry.submit()
            _until(ctx, lambda: gateway.unavailable_replied("charge", retry.id), "no payment 500 before crash")
            ctx.kill()
            retry.check_effects(gateway, {"reserve"}, once=("reserve",))
            # Keep one more transient response to avoid requiring a specific
            # recovery schedule, then allow the gateway to recover.
            gateway.fail("charge", retry.id)
            ctx.restart()
            retry.read()
            _recover_payment(retry, gateway)
            ctx.checkpoint("transient_500_retry")

            done = _Order(ctx, "fulfilled-crash", sku="SKU-B")
            _submit_fulfilled(done, gateway)
            ctx.kill()
            calls = gateway.raw_calls
            ctx.restart()
            done.fulfilled(gateway, once=("reserve", "charge", "dispatch"))
            _replay_no_calls(done, gateway, "fulfilled")
            _require(gateway.raw_calls == calls, "startup contacted the gateway for a fulfilled order")
            ctx.checkpoint("post_fulfilled_replay")

            # One more kill while rolling back, after the gateway applied the
            # release but before its reply. A release receipt may be replayed;
            # acknowledged inventory, payment and refund must not be redone.
            rollback = _Order(ctx, "rollback-crash")
            gateway.fail("dispatch", rollback.id, permanent=True)
            _kill_on(ctx, gateway, rollback, "release", "post_downstream_pre_ack_kill9")
            ctx.restart()
            rollback.read()
            rollback.submit()
            row = rollback.await_state("failed", "cancelled")
            rollback.check_effects(gateway, {"reserve", "charge", "refund", "release"},
                                   once=("reserve", "charge", "refund"), row=row)
            _isolation(ctx, gateway, done, retry, "dispatch", "after_recovery")
            baseline = ctx.peak_sqlite_bytes
            before = gateway.raw_calls
            for _ in range(240):
                _success(done.submit(), "completed retry during soak")
            done.fulfilled(gateway, once=("reserve", "charge", "dispatch"))
            _require(gateway.raw_calls == before, "completed retry soak reached the gateway")
            peak = ctx.peak_sqlite_bytes
            _require(peak <= 8 * 1024 * 1024 and peak - baseline <= 5 * 1024 * 1024,
                     f"SQLite footprint grew excessively during retries: {baseline} -> {peak} bytes")
            ctx.checkpoint("post_recovery_isolation")
