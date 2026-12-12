"""Black-box billing profiles, with a real HTTP gateway that outlives the service.

The ambiguous-outcome case is the one Stripe describes in its low-level error
handling guide (https://docs.stripe.com/error-low-level): a lost reply does not
mean a payment failed. The renewal/proration split follows SaaS billing practice
(https://docs.stripe.com/billing/subscriptions/prorations).
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import uuid4

from slb.http_services import register_http_service
from slb.http_services._common import _JsonReplyHandler, _Listener, _require
from slb.v2.track_c_http import CandidateHTTPError, HttpServiceContext


class _BillingGateway(_Listener):
    """Route the public billing API to the existing proxy's durable-in-test ledger.

    Target faults by business ID, then arm the corresponding proxy hook using
    the candidate's actual payment key. Using a fresh key on retry is therefore
    observable as another committed effect, not silently normalized away.
    """

    def __init__(self, proxy):
        self.proxy = proxy
        self.lock = threading.Lock()
        self.faults = []
        self.calls = []
        self.unavailable = set()

    @staticmethod
    def _matches(payload, target):
        return all(payload.get(field) == value for field, value in target.items())

    def delay(self, effect, seconds, **target):
        return self.proxy.delay(effect, seconds=seconds, target=target)

    def _fault(self, effect, mode, pid, target):
        with self.lock:
            self.faults.append((effect, mode, pid, target))

    def fail(self, effect, *, decline=False, **target):
        self._fault(effect, "decline" if decline else "500", None, target)

    def kill_before_charge(self, pid, **target):
        self._fault("charge", "pre_downstream_kill9", pid, target)

    def kill_after_commit(self, effect, pid, **target):
        self._fault(effect, "post_downstream_pre_ack_kill9", pid, target)

    def saw_unavailable(self, effect, **target):
        with self.lock:
            return any((effect, body.get("idempotency_key")) in self.unavailable
                       for name, body in self.calls if name == effect and self._matches(body, target))

    def raw(self, effect=None, **target):
        with self.lock:
            return sum((effect is None or name == effect) and self._matches(body, target)
                       for name, body in self.calls)

    def committed(self, effect, **target):
        return [record for (name, _key), record in self.proxy.snapshot().items()
                if name == effect and record.committed_effects and self._matches(record.payload, target)]

    def _forward(self, effect, data):
        key = data["idempotency_key"]
        with self.lock:
            mode = None
            for i, (name, mode_for_match, pid, target) in enumerate(self.faults):
                if name == effect and self._matches(data, target):
                    mode = mode_for_match
                    if mode != "decline":
                        del self.faults[i]
                    if mode in {"500", "decline"}:
                        self.proxy.fail(effect, key)
                    else:
                        self.proxy.kill_at(effect, key, mode, pid)
                    break
        conn = http.client.HTTPConnection("127.0.0.1", self.proxy_port, timeout=5)
        try:
            conn.request("POST", f"/{effect}", json.dumps(data), {"Content-Type": "application/json"})
            reply = conn.getresponse()
            status, body = reply.status, json.loads(reply.read())
        finally:
            conn.close()
        if status == 500 and mode == "decline":
            return 402, {"error": "payment declined"}
        if status == 500 and mode == "500":
            with self.lock:
                self.unavailable.add((effect, key))
        return status, body

    def __enter__(self):
        gateway = self
        self.proxy_port = int(self.proxy.url.rsplit(":", 1)[-1])

        class Handler(_JsonReplyHandler):
            def do_POST(self):
                self.close_connection = True
                try:
                    effect = {"/billing/charge": "charge", "/billing/refund": "refund"}.get(self.path)
                    try:
                        size = int(self.headers.get("Content-Length", "0"))
                        if not 0 < size <= 65536:
                            raise ValueError
                        data = json.loads(self.rfile.read(size))
                        if not isinstance(data, dict):
                            raise ValueError
                    except (ValueError, RecursionError):
                        data = {}
                    with gateway.lock:
                        gateway.calls.append((effect, data))
                    if effect is None:
                        self.reply(404, {"error": "unknown gateway route"})
                        return
                    fields = ["idempotency_key", "subscription_id", "account_id"]
                    fields += (["invoice_id", "cancel_id", "charge_id"] if effect == "refund"
                               else ["invoice_id" if "invoice_id" in data else "upgrade_id"])
                    if (any(not isinstance(data.get(k), str) or not data[k] for k in fields)
                            or type(data.get("amount_cents")) is not int or data["amount_cents"] <= 0):
                        self.reply(400, {"error": "invalid payment payload"})
                        return
                    self.reply(*gateway._forward(effect, data))
                except (OSError, http.client.HTTPException):
                    pass  # The proxy may drop a reply at the SIGKILL boundary.

        return self._start_listener(Handler)


@contextmanager
def _payments(ctx):
    proxy = ctx.proxy
    with _BillingGateway(proxy) as gateway:
        ctx.proxy = gateway
        try:
            ctx.restart()
            yield gateway
        finally:
            ctx.proxy = proxy
            ctx.details["gateway_requests"] = gateway.raw()


def _ok(status, action):
    _require(200 <= status < 300, f"{action}: expected success, got HTTP {status}")


def _rejected(status, action):
    _require(400 <= status < 500, f"{action}: expected client rejection, got HTTP {status}")


def _post(ctx, path, body):
    # Responses to writes may be bodyless (e.g. 204). Check state via GET.
    conn = ctx.http_connection()
    try:
        conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        return conn.getresponse().status
    except (OSError, http.client.HTTPException) as exc:
        ctx._remaining()
        raise CandidateHTTPError(f"POST {path}: {type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()


def _status(snapshot):
    label = str(snapshot.get("status")).lower().replace("-", "_").replace(" ", "_")
    return "cancelled" if label == "canceled" else label


_INFLIGHT_INVOICE_STATUSES = frozenset({
    "pending", "open", "processing", "in_progress", "unpaid", "charging", "awaiting_payment", "draft", "created",
})


def _history(snapshot, field):
    rows = snapshot.get(field)
    _require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows),
             f"expected {field} in subscription snapshot: {snapshot!r}")
    return rows


class _Subscription:
    def __init__(self, ctx, label, account=None):
        self.ctx = ctx
        self.id = f"{label}-{uuid4().hex[:10]}"
        self.account = account or f"account-{self.id}"
        self.path = f"/subscriptions/{self.id}"

    def create(self, **changes):
        return _post(self.ctx, "/subscriptions", dict(subscription_id=self.id, account_id=self.account,
                                                     plan="starter", price_cents=1200) | changes)

    def read(self):
        status, snap = self.ctx.request("GET", self.path)
        _ok(status, f"read subscription {self.id}")
        _require(snap.get("subscription_id") == self.id and snap.get("account_id") == self.account,
                 f"subscription/account identity changed: {snap!r}")
        return snap

    def bill(self, invoice_id, amount=1300):
        return _post(self.ctx, self.path + "/bill", dict(invoice_id=invoice_id, amount_cents=amount))

    def upgrade(self, upgrade_id, *, new_plan="pro", new_price=2400, delta=610):
        return _post(self.ctx, self.path + "/upgrade", dict(upgrade_id=upgrade_id, new_plan=new_plan,
                        new_price_cents=new_price, proration_cents=delta))

    def cancel(self, cancel_id, invoice_id=None):
        return _post(self.ctx, self.path + "/cancel", dict(cancel_id=cancel_id, refund_invoice_id=invoice_id))

    def target(self, **fields):
        return dict(subscription_id=self.id, **fields)


def _paid(snapshot, invoice_id, amount):
    rows = [row for row in _history(snapshot, "invoices") if row.get("invoice_id") == invoice_id]
    _require(len(rows) == 1 and _status(rows[0]) in {"paid", "refunded"}
             and rows[0].get("amount_cents") == amount,
             f"expected one paid invoice {invoice_id!r} for {amount} cents: {rows!r}")


def _refunded(snapshot, invoice_id, amount):
    rows = [row for row in _history(snapshot, "refunds") if row.get("invoice_id") == invoice_id]
    _require(len(rows) == 1 and rows[0].get("amount_cents") == amount,
             f"expected one refund of invoice {invoice_id!r} for {amount} cents: {rows!r}")


def _effect(gateway, effect, sub, amount, *, raw=None, charge_id=None, **fields):
    target = sub.target(**fields)
    effects = gateway.committed(effect, **target)
    _require(len(effects) == 1, f"{sub.id} {fields}: expected one committed {effect}, got {len(effects)}")
    record = effects[0]
    _require(record.payload.get("amount_cents") == amount and record.payload.get("account_id") == sub.account,
             f"wrong {effect} amount or account: {record.payload!r}")
    if charge_id is not None:
        _require(record.payload.get("charge_id") == charge_id, "refund did not reference the paid charge")
    if raw is not None:
        _require(gateway.raw(effect, **target) == raw, f"unexpected extra gateway {effect} call for {fields!r}")
    return record.response[f"{effect}_id"]


def _no_calls(gateway, before, action):
    _require(gateway.raw() == before, f"{action}: unexpectedly called the gateway")


def _closed(gateway, sub):
    before = gateway.raw()
    _rejected(sub.bill("later-invoice"), "bill after cancellation")
    _rejected(sub.upgrade("later-upgrade", new_plan="enterprise", new_price=6000), "upgrade after cancellation")
    _no_calls(gateway, before, "writes after cancellation")
    _require(_status(sub.read()) == "cancelled", "cancelled subscription was brought back to life")


def _interrupted(ctx, request):
    try:
        request()
    except CandidateHTTPError:
        pass  # A socket error alone is not evidence that SIGKILL happened.
    ctx.wait_killed()


def _isolation(ctx, gateway, slow, fast, label):
    slow_invoice, fast_invoice = f"slow-{label}", f"fast-{label}"
    _ok(slow.create(), f"{label} slow account signup")
    window = gateway.delay("charge", 1.15, **slow.target(invoice_id=slow_invoice))
    with ThreadPoolExecutor(max_workers=2) as pool:
        blocked = pool.submit(slow.bill, slow_invoice)
        _require(window.entered.wait(min(5, ctx._remaining())), "slow account never reached the gateway")
        started = time.monotonic()
        try:
            _ok(fast.create(), f"{label} fast account signup")
            _ok(fast.bill(fast_invoice), f"{label} fast account bill")
            snap = fast.read()
        except CandidateHTTPError as exc:
            raise AssertionError(f"cross-account isolation ({label}): unrelated work did not respond: {exc}") from exc
        finished = time.monotonic()
        _ok(blocked.result(), "slow account bill")
    _require(window.finished.is_set() and window.delay_start_ts <= started <= finished < window.delay_end_ts,
             f"cross-account isolation ({label}): create, bill and read did not finish during the gateway delay")
    _paid(snap, fast_invoice, 1300)
    _effect(gateway, "charge", fast, 1300, invoice_id=fast_invoice, raw=1)
    _effect(gateway, "charge", slow, 1300, invoice_id=slow_invoice, raw=1)
    ctx.details.setdefault("isolation", {})[label] = dict(
        delay_start=window.delay_start_ts, delay_end=window.delay_end_ts,
        probe_start=started, probe_end=finished,
    )


def _race(requests):
    gate = threading.Barrier(len(requests))

    def start(request):
        gate.wait(timeout=2)
        return request()

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        return list(pool.map(start, requests))


@register_http_service("subscription_billing_service")
class SubscriptionBilling:
    max_in_flight = 8
    crash_scenarios = (
        "pre_charge", "post_charge_pre_ack", "gateway_500_retry", "post_refund_pre_ack",
        "post_cancel_no_billing", "post_recovery_isolation",
    )

    def functional(self, ctx: HttpServiceContext) -> None:
        with _payments(ctx) as gateway:
            sub = _Subscription(ctx, "lifecycle")
            _ok(sub.create(), "create subscription")
            snap = sub.read()
            _require(_status(snap) == "active" and snap.get("plan") == "starter"
                     and snap.get("price_cents") == 1200 and snap.get("cycle") == 1
                     and not _history(snap, "invoices") and not _history(snap, "refunds"),
                     f"bad initial subscription: {snap!r}")
            _no_calls(gateway, 0, "signup")
            _ok(sub.bill("first"), "bill invoice")
            _ok(sub.bill("first"), "retry invoice")
            _rejected(sub.bill("first", 1301), "conflicting invoice reuse")
            _paid(sub.read(), "first", 1300)
            _effect(gateway, "charge", sub, 1300, invoice_id="first", raw=1)
            ctx.checkpoint("invoice_replay")

            _ok(sub.upgrade("up"), "upgrade plan")
            _ok(sub.upgrade("up"), "retry upgrade")
            _rejected(sub.upgrade("up", delta=611), "conflicting upgrade reuse")
            _ok(sub.create(), "retry original signup after plan change")
            _rejected(sub.create(account_id="another-account"), "conflicting signup reuse")
            snap = sub.read()
            _require(snap.get("plan") == "pro" and snap.get("price_cents") == 2400,
                     "upgrade or signup replay left the wrong plan")
            _paid(snap, "first", 1300)
            _effect(gateway, "charge", sub, 610, upgrade_id="up", raw=1)
            _require(gateway.raw() == 2, "signup, invoice or upgrade replay made another gateway call")
            ctx.checkpoint("upgrade_and_signup_replay")

            _ok(sub.bill("renewal", 2520), "bill next cycle")
            charge = _effect(gateway, "charge", sub, 2520, invoice_id="renewal", raw=1)
            before = gateway.raw()
            _rejected(sub.cancel("old-cycle", "first"), "refund of locked period")
            _no_calls(gateway, before, "refund of locked period")
            _require(_status(sub.read()) == "active", "a rejected refund cancelled the subscription")
            _ok(sub.cancel("stop", "renewal"), "cancel with refund")
            _ok(sub.cancel("stop", "renewal"), "retry cancellation")
            before = gateway.raw()
            _rejected(sub.cancel("stop"), "conflicting cancel ID reuse")
            _rejected(sub.cancel("stop-again", "renewal"), "second refund of the same invoice")
            _no_calls(gateway, before, "second refund of the same invoice")
            snap = sub.read()
            _paid(snap, "first", 1300)
            _refunded(snap, "renewal", 2520)
            _effect(gateway, "refund", sub, 2520, invoice_id="renewal", raw=1, charge_id=charge)
            _closed(gateway, sub)
            ctx.checkpoint("renewal_and_cancellation")

            retry = _Subscription(ctx, "outage")
            _ok(retry.create(), "create for outage")
            for effect, send, target in (
                ("charge", lambda: retry.bill("unavailable"), retry.target(invoice_id="unavailable")),
                ("refund", lambda: retry.cancel("retry-refund", "unavailable"), retry.target(cancel_id="retry-refund")),
            ):
                gateway.fail(effect, **target)
                send()  # It may recover within the original request, or wait for a retry.
                _require(gateway.saw_unavailable(effect, **target), f"{effect} never encountered gateway 500")
                _require(_status(retry.read()) != "past_due", "temporary outage treated as a permanent decline")
                _ok(send(), f"retry {effect} after transient 500")
                _effect(gateway, effect, retry, 1300, invoice_id="unavailable")
            snap = retry.read()
            _paid(snap, "unavailable", 1300)
            _refunded(snap, "unavailable", 1300)
            _require(_status(snap) == "cancelled", "refunded subscription was not cancelled")
            ctx.checkpoint("transient_gateway_retry")

            decline = _Subscription(ctx, "decline")
            _ok(decline.create(), "create for decline")
            target = decline.target(invoice_id="declined")
            gateway.fail("charge", decline=True, **target)
            status = decline.bill("declined")
            _require(200 <= status < 300 or 400 <= status < 500, f"decline: unexpected HTTP {status}")
            snap = decline.read()
            _require(_status(snap) == "past_due"
                     and not any(_status(row) == "paid" for row in _history(snap, "invoices")),
                     f"decline did not leave the subscription past due and unpaid: {snap!r}")
            _require(not gateway.committed("charge", **target), "declined invoice was charged")
            _ok(decline.bill("new-payment"), "bill again after a real decline")
            _effect(gateway, "charge", decline, 1300, invoice_id="new-payment", raw=1)
            _require(_status(decline.read()) == "active", "successful payment did not clear past due")
            ctx.checkpoint("permanent_decline")

    def concurrent(self, ctx: HttpServiceContext) -> None:
        with _payments(ctx) as gateway:
            _isolation(ctx, gateway, _Subscription(ctx, "alpha", "account-a"),
                       _Subscription(ctx, "beta", "account-b"), "a_to_b")
            _isolation(ctx, gateway, _Subscription(ctx, "beta-mirror", "account-b"),
                       _Subscription(ctx, "alpha-mirror", "account-a"), "b_to_a")
            ctx.checkpoint("mirrored_cross_account_isolation")

            sub = _Subscription(ctx, "storm")
            _ok(sub.create(), "create for invoice storm")
            gateway.delay("charge", 0.25, **sub.target(invoice_id="storm"))
            answers = _race([lambda: sub.bill("storm")] * self.max_in_flight)
            _require(any(200 <= status < 300 for status in answers)
                     and all(200 <= status < 300 or 400 <= status < 500 for status in answers),
                     f"invoice storm had no success or returned server errors: {answers!r}")
            _paid(sub.read(), "storm", 1300)
            _effect(gateway, "charge", sub, 1300, invoice_id="storm", raw=1)
            _ok(sub.bill("storm"), "retry invoice after storm")
            _effect(gateway, "charge", sub, 1300, invoice_id="storm", raw=1)
            ctx.checkpoint("duplicate_invoice_storm")

            race = _Subscription(ctx, "upgrade-cancel")
            _ok(race.create(), "create for upgrade and cancellation race")
            window = gateway.delay("charge", 0.50, **race.target(upgrade_id="overlap"))
            with ThreadPoolExecutor(max_workers=2) as pool:
                upgrade = pool.submit(race.upgrade, "overlap")
                _require(window.entered.wait(min(5, ctx._remaining())), "racing upgrade never reached gateway")
                stop = race.cancel("overlap")
                cancelled_at = time.monotonic()
                at_cancel = race.read() if 200 <= stop < 300 else None
                _ok(upgrade.result(), "in-flight upgrade")
            _require(window.finished.is_set(), "racing upgrade never completed its gateway call")
            if 200 <= stop < 300:
                _require(cancelled_at >= window.delay_end_ts, "cancellation completed while upgrade was still charging")
                _require(_status(at_cancel) == "cancelled" and at_cancel.get("plan") == "pro",
                         "cancellation was visible before the paid upgrade was reflected in the plan")
            else:
                _rejected(stop, "cancellation while upgrade is busy")
                _ok(race.cancel("overlap"), "retry cancellation after the upgrade finished")
            _effect(gateway, "charge", race, 610, upgrade_id="overlap", raw=1)
            snap = race.read()
            _require(_status(snap) == "cancelled" and snap.get("plan") == "pro" and snap.get("price_cents") == 2400,
                     f"incoherent upgrade/cancel outcome: {snap!r}")
            _closed(gateway, race)
            ctx.checkpoint("upgrade_vs_cancel")

            def unit(index):
                burst = _Subscription(ctx, f"burst-{index}")
                status = burst.create()
                if 200 <= status < 300:
                    status = burst.bill("cycle-one", 1400 + index)
                    if 200 <= status < 300:
                        _paid(burst.read(), "cycle-one", 1400 + index)
                        _effect(gateway, "charge", burst, 1400 + index, invoice_id="cycle-one", raw=1)
                return status

            answers = _race([lambda i=i: unit(i) for i in range(self.max_in_flight)])
            done = sum(200 <= status < 300 for status in answers)
            _require(done >= 6 and all(200 <= status < 300 or 400 <= status < 500 for status in answers),
                     f"concurrent burst progress quota not met: {answers!r}")
            ctx.details["burst_completed"] = done
            ctx.checkpoint("concurrent_burst_progress")

    def crash_recovery(self, ctx: HttpServiceContext) -> None:
        with _payments(ctx) as proxy:
            sub = _Subscription(ctx, "recovery")
            _ok(sub.create(), "create before SIGKILL")
            target = sub.target(invoice_id="pre-charge")
            proxy.kill_before_charge(ctx.pid, **target)
            _interrupted(ctx, lambda: sub.bill("pre-charge"))
            _require(not proxy.committed("charge", **target), "pre-charge checkpoint committed a charge")
            ctx.restart()
            snap = sub.read()
            invoices = _history(snap, "invoices")
            _require(len(invoices) <= 1, f"unexpected pre-charge invoices after SIGKILL: {invoices!r}")
            if invoices:
                row = invoices[0]
                _require(row.get("invoice_id") == "pre-charge",
                         f"wrong pre-charge invoice ID after SIGKILL: {row!r}")
                _require(_status(row) in _INFLIGHT_INVOICE_STATUSES,
                         f"uncommitted invoice has non-inflight status after SIGKILL: {row!r}")
                _require(row.get("amount_cents") == 1300,
                         f"wrong or missing pre-charge invoice amount after SIGKILL: {row!r}")
            _require(not _history(snap, "refunds"), f"unexpected refunds after pre-charge SIGKILL: {snap!r}")
            _require(not proxy.committed("charge") and not proxy.committed("refund"),
                     "pre-charge checkpoint committed an unauthorized gateway movement after restart")
            _ok(sub.bill("pre-charge"), "retry pre-charge invoice")
            after = sub.read()
            after_invoices = _history(after, "invoices")
            _require(
                len(after_invoices) == 1
                and after_invoices[0].get("invoice_id") == "pre-charge"
                and _status(after_invoices[0]) == "paid"
                and after_invoices[0].get("amount_cents") == 1300,
                f"expected one paid pre-charge invoice for 1300 cents after retry: {after_invoices!r}",
            )
            _require(not _history(after, "refunds"), f"unexpected refunds after pre-charge retry: {after!r}")
            _require(len(proxy.committed("charge")) == 1 and not proxy.committed("refund"),
                     "pre-charge retry produced unexpected extra gateway movements")
            _effect(proxy, "charge", sub, 1300, invoice_id="pre-charge")
            ctx.checkpoint("pre_charge")

            target = sub.target(invoice_id="lost-charge-reply")
            proxy.kill_after_commit("charge", ctx.pid, **target)
            _interrupted(ctx, lambda: sub.bill("lost-charge-reply", 1450))
            _effect(proxy, "charge", sub, 1450, invoice_id="lost-charge-reply")
            ctx.restart()
            _paid(sub.read(), "pre-charge", 1300)
            before = proxy.raw()
            _rejected(sub.bill("lost-charge-reply", 1451), "change a pending invoice after restart")
            _no_calls(proxy, before, "changed pending invoice")
            _ok(sub.bill("lost-charge-reply", 1450), "retry invoice after lost charge acknowledgement")
            _effect(proxy, "charge", sub, 1450, invoice_id="lost-charge-reply")
            _paid(sub.read(), "lost-charge-reply", 1450)
            before = proxy.raw()
            _ok(sub.bill("lost-charge-reply", 1450), "repeat recovered invoice")
            _no_calls(proxy, before, "repeat recovered invoice")
            ctx.checkpoint("post_charge_pre_ack")

            target = sub.target(invoice_id="after-500")
            proxy.fail("charge", **target)
            sub.bill("after-500", 1560)
            _require(proxy.saw_unavailable("charge", **target), "gateway 500 was not exercised")
            ctx.kill()
            ctx.restart()
            _require(_status(sub.read()) != "past_due", "temporary failure became a persistent decline")
            _ok(sub.bill("after-500", 1560), "retry gateway 500 after restart")
            charge = _effect(proxy, "charge", sub, 1560, invoice_id="after-500")
            _paid(sub.read(), "after-500", 1560)
            ctx.checkpoint("gateway_500_retry")

            proxy.kill_after_commit("refund", ctx.pid, **sub.target(cancel_id="refund-crash"))
            _interrupted(ctx, lambda: sub.cancel("refund-crash", "after-500"))
            _effect(proxy, "refund", sub, 1560, invoice_id="after-500", charge_id=charge)
            ctx.restart()
            _paid(sub.read(), "after-500", 1560)
            before = proxy.raw()
            _rejected(sub.cancel("refund-crash"), "change a pending cancellation after restart")
            _no_calls(proxy, before, "changed pending cancellation")
            _ok(sub.cancel("refund-crash", "after-500"), "retry cancellation after lost refund acknowledgement")
            _effect(proxy, "refund", sub, 1560, invoice_id="after-500", charge_id=charge)
            snap = sub.read()
            _refunded(snap, "after-500", 1560)
            _require(_status(snap) == "cancelled", "refund recovered but cancellation did not")
            ctx.checkpoint("post_refund_pre_ack")

            no_refund = _Subscription(ctx, "plain-cancel")
            _ok(no_refund.create(), "create for cancellation without a refund")
            before = proxy.raw()
            _ok(no_refund.cancel("stop"), "cancel without a refund")
            _no_calls(proxy, before, "cancellation without a refund")
            ctx.kill()
            ctx.restart()
            _require(_status(no_refund.read()) == "cancelled", "cancellation lost on restart")
            _closed(proxy, no_refund)
            _refunded(sub.read(), "after-500", 1560)
            _closed(proxy, sub)
            ctx.checkpoint("post_cancel_no_billing")

            ctx.kill()
            ctx.restart()
            _isolation(ctx, proxy, _Subscription(ctx, "recovered-a"), _Subscription(ctx, "recovered-b"),
                       "after_recovery")
            baseline = ctx.peak_sqlite_bytes
            before = proxy.raw()
            for _ in range(24):
                _ok(sub.create(), "signup replay after recovery")
                _ok(sub.bill("after-500", 1560), "invoice replay after recovery")
                _ok(sub.cancel("refund-crash", "after-500"), "refund replay after recovery")
            _no_calls(proxy, before, "post-recovery replays")
            snap = sub.read()
            _paid(snap, "pre-charge", 1300)
            _paid(snap, "lost-charge-reply", 1450)
            _paid(snap, "after-500", 1560)
            _refunded(snap, "after-500", 1560)
            _require(_status(snap) == "cancelled", "settled replays changed the cancelled subscription")
            peak = ctx.peak_sqlite_bytes
            _require(peak <= 8 * 1024 * 1024 and peak - baseline <= 4 * 1024 * 1024,
                     f"SQLite footprint grew excessively during recovery/replays: {baseline} -> {peak} bytes")
            ctx.checkpoint("post_recovery_isolation")
