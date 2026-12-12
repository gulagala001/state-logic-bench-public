"""Black-box notification inbox profiles over a persistent gateway ledger.

Mattermost #31215 documents users losing track of muted unread conversations;
PR #36688 describes a server-synced Activity inbox with individual and bulk
read controls (https://github.com/mattermost/mattermost/issues/31215 and
https://github.com/mattermost/mattermost/pull/36688). OneSignal documents the
push retry problem and the receiver's deduplication contract
(https://documentation.onesignal.com/reference/idempotent-notification-requests).
This fixture models those failure classes, not either product's API.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from urllib.parse import quote
from uuid import uuid4

from slb.http_services import register_http_service
from slb.http_services._common import _JsonReplyHandler, _Listener, _require
from slb.v2.track_c_http import CandidateHTTPError, HttpServiceContext


_EFFECT = "charge"  # The shared proxy's generic idempotent effect slot.
_FIELDS = ("notification_id", "channel", "priority", "message")
_SLOW = 1.3
_WAIT = 4.0


@dataclass
class _PushFault:
    kill: tuple[str, int] | None = None
    unavailable: bool = False
    fail_once: bool = False
    lost_ack: str | None = None
    failed: threading.Event = field(default_factory=threading.Event)
    committed_without_ack: threading.Event = field(default_factory=threading.Event)


class _Gateway(_Listener):
    """Translate /push/send to the real proxy without rewriting sender keys.

    Delay timestamps and both commit-boundary kills come from the stock proxy.
    A missing acknowledgement can also be injected *after* its ledger commits;
    the ledger, and the adapter, stay up for every candidate restart.
    """

    def __init__(self, ledger):
        self.ledger = ledger
        self.port = int(ledger.url.rsplit(":", 1)[1])
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.calls = {}
        self.acks = {}
        self.faults = {}

    def inject(self, item, **options):
        fault = _PushFault(**options)
        with self.lock:
            self.faults[item.identity] = fault
        return fault

    def restore(self, item):
        with self.lock:
            self.faults.pop(item.identity, None)

    def delay(self, item, *, seconds=_SLOW):
        return self.ledger.delay(_EFFECT, seconds=seconds, target={
            "user_id": item.user.id, "notification_id": item.id,
        })

    def raw(self, item):
        with self.lock:
            return self.calls.get(item.identity, 0)

    def acknowledged(self, item):
        with self.lock:
            return self.acks.get(item.identity, 0) > 0

    def committed(self, item):
        return [rec.payload for rec in self.ledger.snapshot().values()
                if rec.committed_effects and _identity(rec.payload) == item.identity]

    def forward(self, payload):
        identity = _identity(payload)
        key = payload["idempotency_key"]
        with self.lock:
            fault = self.faults.get(identity)
            drop = None
            if fault is not None:
                if fault.kill:
                    phase, pid = fault.kill
                    self.ledger.kill_at(_EFFECT, key, phase, pid)
                    fault.kill = None
                if fault.fail_once:
                    self.ledger.fail(_EFFECT, key)
                    fault.fail_once = False
                elif fault.unavailable:
                    return 503, {"error": "push gateway is temporarily down"}, fault.failed.set
                drop, fault.lost_ack = fault.lost_ack, None
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            conn.request("POST", f"/{_EFFECT}", json.dumps(payload), {"Content-Type": "application/json"})
            reply = conn.getresponse()
            code, body = reply.status, json.loads(reply.read())
        if code == 500 and fault is not None:
            return code, body, fault.failed.set
        if code != 200:
            return code, body, lambda: None
        if drop:
            fault.committed_without_ack.set()
            if drop == "timeout":
                self.stop.wait(2.5)
            return None

        def ack():
            with self.lock:
                self.acks[identity] = self.acks.get(identity, 0) + 1

        return 200, {"push_id": body[f"{_EFFECT}_id"]}, ack

    def __enter__(self):
        gateway = self

        class Handler(_JsonReplyHandler):
            def do_POST(self):
                try:
                    if self.path != "/push/send":
                        self.reply(404, {"error": "unknown push route"})
                        return
                    try:
                        size = int(self.headers.get("Content-Length", "0"))
                        if not 0 < size <= 65_536:
                            raise ValueError("invalid body size")
                        body = json.loads(self.rfile.read(size))
                        if not isinstance(body, dict):
                            raise ValueError("expected a push object")
                        identity = _identity(body)
                        if all(_text(component) for component in identity):
                            with gateway.lock:
                                gateway.calls[identity] = gateway.calls.get(identity, 0) + 1
                        key = body.get("idempotency_key", self.headers.get("Idempotency-Key"))
                        if not all(_text(value) for value in (key, body.get("user_id"),
                                                              *(body.get(name) for name in _FIELDS))):
                            raise ValueError("missing push fields")
                    except (ValueError, RecursionError):
                        self.reply(400, {"error": "invalid push"})
                        return
                    payload = {name: body[name] for name in ("user_id", *_FIELDS)}
                    result = gateway.forward(dict(payload, idempotency_key=key))
                    if result is not None:
                        status, response, after_reply = result
                        self.reply(status, response)
                        after_reply()
                except (OSError, http.client.HTTPException):
                    pass  # Deliberately absent reply at a proxy SIGKILL hook.

        return self._start_listener(Handler)

    def __exit__(self, *_exc):
        self.stop.set()
        super().__exit__(*_exc)


@contextmanager
def _push_gateway(ctx):
    ledger = ctx.proxy
    with _Gateway(ledger) as gateway:
        ctx.proxy = gateway
        try:
            ctx.restart()
            yield gateway
        finally:
            ctx.proxy = ledger
            with gateway.lock:
                ctx.details["push_requests"] = sum(gateway.calls.values())


def _identity(payload):
    return payload.get("user_id"), payload.get("notification_id")


def _text(value):
    return isinstance(value, str) and bool(value)


def _ok(status, action):
    _require(200 <= status < 300, f"{action}: expected HTTP success, got {status}")


def _rejected(status, action):
    _require(400 <= status < 500, f"{action}: expected a client rejection, got HTTP {status}")


def _post(ctx, path, body):
    # Judge mutations by later observations, not their response bodies (e.g. 204).
    with closing(ctx.http_connection()) as conn:
        try:
            conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
            return conn.getresponse().status
        except (OSError, http.client.HTTPException) as exc:
            ctx._remaining()
            raise CandidateHTTPError(f"POST {path}: {type(exc).__name__}: {exc}") from exc


class _User:
    def __init__(self, ctx, label):
        self.ctx = ctx
        self.id = f"{label}-{uuid4().hex[:10]}"
        self.path = f"/users/{quote(self.id, safe='')}"

    def item(self, label, *, channel="mentions", priority="high", id=None):
        return _Notification(self, id or f"{label}-{uuid4().hex[:10]}", channel, priority, label)

    def inbox(self):
        status, view = self.ctx.request("GET", self.path + "/inbox")
        _ok(status, "read inbox")
        _require(view.get("user_id") == self.id, f"wrong user's inbox: {view!r}")
        cursor, read_through = view.get("cursor"), view.get("read_through")
        _require(type(cursor) is int and type(read_through) is int and 0 <= read_through <= cursor,
                 f"invalid inbox cursor or read watermark: {view!r}")
        rows = view.get("notifications")
        _require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows),
                 f"invalid inbox notifications: {view!r}")
        ids = [row.get("notification_id") for row in rows]
        _require(all(_text(item_id) for item_id in ids) and len(ids) == len(set(ids)),
                 f"missing or duplicate notification IDs: {ids!r}")
        for row in rows:
            seq = row.get("seq")
            _require(row.get("user_id", self.id) == self.id and type(seq) is int and 0 < seq <= cursor
                     and type(row.get("read")) is bool, f"wrong user or invalid notification: {row!r}")
        return view

    def mutes(self):
        status, view = self.ctx.request("GET", self.path + "/mutes")
        _ok(status, "read mute preferences")
        channels = view.get("muted_channels")
        _require(view.get("user_id") == self.id and isinstance(channels, list) and all(map(_text, channels)),
                 f"invalid mute preferences: {view!r}")
        return set(channels)

    def mute(self, channel, muted=True):
        _ok(_post(self.ctx, self.path + "/mutes/" + quote(channel, safe=""), {"muted": muted}),
            "update mute preference")

    def clear(self, through):
        return _post(self.ctx, self.path + "/inbox/read-all", {"through": through})


@dataclass(frozen=True)
class _Notification:
    user: _User
    id: str
    channel: str
    priority: str
    message: str

    @property
    def identity(self):
        return self.user.id, self.id

    @property
    def payload(self):
        return dict(notification_id=self.id, channel=self.channel, priority=self.priority, message=self.message)

    def submit(self, **changes):
        return _post(self.user.ctx, self.user.path + "/inbox", self.payload | changes)

    def mark(self):
        return _post(self.user.ctx, self.user.path + f"/inbox/{quote(self.id, safe='')}/read", {})

    def row(self, view=None):
        view = self.user.inbox() if view is None else view
        for row in view["notifications"]:
            if row.get("notification_id") == self.id:
                _require(all(row.get(key) == value for key, value in self.payload.items()),
                         f"notification payload changed for {self.message}: {row!r}")
                return row
        return None


def _state(row):
    status = str(row.get("push_status", "")).lower().replace("-", "_").replace(" ", "_")
    if status in {"delivered", "pushed", "success", "completed"}:
        return "sent"
    if status in {"skipped", "not_applicable", "muted", "none", "not_needed", "not_required"}:
        return "suppressed"
    return status


def _present(item, view=None):
    row = item.row(view)
    _require(row is not None, f"accepted notification {item.message!r} not durable or missing before replay")
    return row


def _read(item, expected, view=None):
    row = _present(item, view)
    _require(row["read"] is expected,
             f"read watermark or individual read incorrect for {item.message}: expected read={expected}, got {row!r}")
    return row


def _sent(item, gateway, *, retry=False, until=None):
    until = time.monotonic() + _WAIT if until is None else until
    next_replay = time.monotonic() + 0.18
    while True:
        row = _present(item)
        commits = gateway.committed(item)
        _require(len(commits) <= 1, f"duplicate push committed for {item.message}: {len(commits)} effects")
        if _state(row) == "sent" and commits and gateway.acknowledged(item):
            expected = dict(item.payload, user_id=item.user.id)
            _require(all(commits[0].get(field) == value for field, value in expected.items()),
                     f"push payload changed for {item.message}: {commits[0]!r}")
            return row
        now = time.monotonic()
        _require(now < until, f"push for {item.message} did not settle with a gateway receipt: {row!r}")
        if retry and now >= next_replay:
            _submit_during_fault(item)
            next_replay = time.monotonic() + 0.35
        time.sleep(0.02)


def _submit_during_fault(item):
    # Some servers acknowledge acceptance independently from the first push;
    # others let a producer know that it should retry when dispatch fails.
    try:
        status = item.submit()
    except CandidateHTTPError:
        return  # The public inbox still has to show the accepted item.
    _require(200 <= status < 300 or 500 <= status < 600,
             f"enqueue {item.message} during push fault: unexpected HTTP {status}")


def _quiet(gateway, expected, reason):
    # Observe the gateway through a short quiet interval, including background
    # dispatches that a candidate scheduled just before returning to the client.
    end = time.monotonic() + 0.18
    while True:
        for item, raw in expected:
            got = gateway.raw(item)
            _require(got == raw, f"{reason}: unexpected gateway call for {item.message} ({got} vs {raw})")
        if time.monotonic() >= end:
            return
        time.sleep(0.02)


def _eligible(item, gateway):
    _ok(item.submit(), f"ingest {item.message}")
    return _sent(item, gateway)


def _suppressed(item, gateway):
    row = _present(item)
    _require(_state(row) == "suppressed" and gateway.raw(item) == 0,
             f"mute/priority policy should suppress {item.message}, got {row!r}")
    return row


def _race(*operations):
    gate = threading.Barrier(len(operations))

    def run(operation):
        gate.wait(timeout=3)
        return operation()

    with ThreadPoolExecutor(max_workers=len(operations)) as pool:
        return list(pool.map(run, operations))


def _isolation(ctx, gateway, slower, faster, label):
    slow = slower.item(f"slow push {label}")
    fast = faster.item(f"unrelated push {label}")
    window = gateway.delay(slow)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            submit = pool.submit(slow.submit)
            _require(window.entered.wait(5), "slow push did not reach gateway")
            start = time.monotonic()
            faster.inbox()
            read_end = time.monotonic()
            _ok(fast.submit(), "unrelated notification intake")
            _ok(fast.mark(), "unrelated individual read")
            _read(fast, True)
            write_end = time.monotonic()
            _sent(fast, gateway, until=window.delay_start_ts + _SLOW)
            push_end = time.monotonic()
            _ok(submit.result(), "slow notification intake")
            _require(window.finished.wait(5), "gateway delay did not end")
        _require(window.delay_start_ts <= start <= read_end <= write_end <= push_end < window.delay_end_ts,
                 "unrelated read, writes and push must finish inside the actual delay window")
    except (CandidateHTTPError, AssertionError) as exc:
        raise AssertionError(f"cross-user isolation ({label}): {exc}") from exc
    _sent(slow, gateway)
    ctx.details.setdefault("isolation", {})[label] = {
        "delay_start": window.delay_start_ts, "probe_start": start, "read_end": read_end,
        "writes_end": write_end, "probe_end": push_end, "delay_end": window.delay_end_ts,
    }


def _crash_at_gateway(ctx, gateway, item, phase, *, committed):
    gateway.inject(item, kill=(phase, ctx.pid))
    _submit_during_fault(item)
    ctx.wait_killed()
    _require(gateway.raw(item) == 1 and len(gateway.committed(item)) == committed,
             f"wrong push observations at SIGKILL boundary {phase}")
    ctx.restart()
    _present(item)  # A producer replay must not be able to mask a lost inbox row.
    _sent(item, gateway, retry=True)
    _require(gateway.raw(item) >= 2, f"push was not reconciled after {phase}")
    raw = gateway.raw(item)
    _ok(item.submit(), "settled replay after SIGKILL")
    _quiet(gateway, [(item, raw)], "settled crash replay")


@register_http_service("notification_inbox_service")
class NotificationInboxService:
    max_in_flight = 8
    crash_scenarios = (
        "pre_push_commit", "post_push_pre_ack", "retry_after_transient",
        "read_progress_survives", "mute_preferences_survive", "post_recovery_isolation",
    )

    def functional(self, ctx: HttpServiceContext):
        with _push_gateway(ctx) as gateway:
            alice, bob = _User(ctx, "laptop-phone"), _User(ctx, "other-user")
            _require(alice.inbox()["notifications"] == [], "a new user must start with an empty inbox")
            first = alice.item("You were mentioned in the review", channel="team / review")
            original = _eligible(first, gateway)
            calls = gateway.raw(first)
            _ok(first.submit(), "identical ingest replay")
            for change in ({"message": "replaced message"}, {"channel": "different channel"},
                           {"priority": "normal"}):
                _rejected(first.submit(**change), "conflicting notification payload")
            _require(_read(first, False)["seq"] == original["seq"], "replay changed the original sequence")
            _require(bob.inbox()["notifications"] == [], "inbox exposed another user's notification")
            _rejected(_Notification(bob, first.id, first.channel, first.priority, first.message).mark(),
                      "reading another user's item")
            with_same_id = bob.item("A separate invitation", id=first.id)
            _eligible(with_same_id, gateway)
            _quiet(gateway, [(first, calls)], "settled notification replay re-dispatched a push")
            ctx.checkpoint("ingestion_and_replay")

            alice.mute(first.channel)
            _require(alice.mutes() == {first.channel} and not bob.mutes(), "mute is not channel/user scoped")
            muted = alice.item("Muted review remains visible", channel=first.channel)
            low = alice.item("Routine activity summary", priority="normal")
            for item in (muted, low):
                _ok(item.submit(), "store a quiet notification")
                _suppressed(item, gateway)
                _read(item, False)
            _eligible(alice.item("Unmuted incident alert", channel="on-call"), gateway)
            _eligible(bob.item("Same channel but a different user", channel=first.channel), gateway)
            alice.mute(first.channel, False)
            _require(not alice.mutes(), "unmute did not take effect")
            _ok(muted.submit(), "replay of previously muted item")
            _eligible(alice.item("New assignment after unmute", channel=first.channel), gateway)
            _suppressed(muted, gateway)
            _quiet(gateway, [(muted, 0), (low, 0)], "mute/priority policy or retroactive push")
            ctx.checkpoint("mute_policy")

            old_cursor = alice.inbox()["cursor"]
            later = alice.item("New since older device fetched", priority="normal")
            newest = alice.item("Latest since older device fetched", priority="normal")
            for item in later, newest:
                _ok(item.submit(), "new notification after cursor")
            _ok(newest.mark(), "individual read")
            _ok(newest.mark(), "individual read replay")
            _read(later, False)
            _read(newest, True)
            _ok(alice.clear(old_cursor), "clear through stale snapshot")
            _read(later, False)
            _read(low, True)
            modern = alice.inbox()["cursor"]
            _ok(alice.clear(modern), "clear through newer snapshot")
            _ok(alice.clear(old_cursor), "stale read-all replay")
            _read(later, True)
            _read(newest, True)
            _require(alice.inbox()["read_through"] == modern, "read watermark regressed under stale replay")
            ahead = alice.clear(modern + 10_000)
            _require(200 <= ahead < 300 or 400 <= ahead < 500,
                     f"future read cursor should be bounded or rejected, got HTTP {ahead}")
            next_item = alice.item("First delivery after future cursor", priority="normal")
            _ok(next_item.submit(), "accept a fresh item after future read-all")
            _read(next_item, False)
            _read(with_same_id, False)
            ctx.checkpoint("read_watermarks")

            transient = alice.item("Recover a temporarily failing push")
            failed = gateway.inject(transient, fail_once=True)
            _submit_during_fault(transient)
            _require(failed.failed.wait(_WAIT), "transient gateway failure was not exercised")
            _present(transient)
            _sent(transient, gateway, retry=True)
            _require(gateway.raw(transient) >= 2, "transient gateway failure was not retried")
            for mode in ("drop", "timeout"):
                ambiguous = alice.item(f"Gateway accepted but reply was lost ({mode})")
                fault = gateway.inject(ambiguous, lost_ack=mode)
                _submit_during_fault(ambiguous)
                _require(fault.committed_without_ack.wait(_WAIT), "did not exercise ambiguous committed push")
                _sent(ambiguous, gateway, retry=True)
                _require(gateway.raw(ambiguous) >= 2, "ambiguous gateway receipt was not reconciled")
                raw = gateway.raw(ambiguous)
                _ok(ambiguous.submit(), "replay after reconciliation")
                _quiet(gateway, [(ambiguous, raw)], "reconciled push re-dispatched on replay")
                _require(len(gateway.committed(ambiguous)) == 1, "ambiguous retry duplicated a committed push")
            ctx.checkpoint("transient_and_ambiguous_push")

    def concurrent(self, ctx: HttpServiceContext):
        with _push_gateway(ctx) as gateway:
            alice, bob = _User(ctx, "user-a"), _User(ctx, "user-b")
            _isolation(ctx, gateway, alice, bob, "a_to_b")
            _isolation(ctx, gateway, bob, alice, "b_to_a")
            ctx.checkpoint("mirrored_cross_user_isolation")

            repeated = alice.item("Same producer retries from several workers")
            window = gateway.delay(repeated, seconds=0.25)
            for status in _race(*([repeated.submit] * self.max_in_flight)):
                _ok(status, "concurrent identical intake")
            _require(window.finished.wait(_WAIT), "duplicate storm never made a push attempt")
            first = _sent(repeated, gateway)
            _quiet(gateway, [(repeated, 1)], "duplicate storm re-dispatched a push")
            _require(_present(repeated)["seq"] == first["seq"], "duplicate storm changed the original sequence")
            ctx.checkpoint("concurrent_duplicate_storm")

            marks = [bob.item(f"Seen by device {index}", priority="normal") for index in range(3)]
            for item in marks:
                _ok(item.submit(), "seed device snapshot")
            before = bob.inbox()
            baseline = before["cursor"]
            stale = _present(marks[0], before)["seq"]
            arriving = [bob.item(f"Fresh concurrent notification {index}", priority="normal") for index in range(4)]
            ops = [lambda: bob.clear(baseline), lambda: bob.clear(stale), marks[1].mark,
                   *(item.submit for item in arriving), lambda: bob.clear(baseline)]
            for status in _race(*ops):
                _ok(status, "concurrent device and producer progress")
            _ok(bob.clear(stale), "late device retry after concurrent read advances")
            view = bob.inbox()
            _require(view["read_through"] == baseline, "concurrent device read watermark regressed or skipped forward")
            for item in marks:
                _read(item, True, view)
            for item in arriving:
                _read(item, False, view)
            ctx.checkpoint("concurrent_device_watermarks")

            # An eligible item has crossed admission, but the gateway is still
            # down. Its fate must not be recomputed when a mute races with retry.
            channel = "announcements"
            pending = alice.item("Eligible before device muted channel", channel=channel)
            fault = gateway.inject(pending, unavailable=True)
            _submit_during_fault(pending)
            _require(fault.failed.wait(_WAIT), "pending push did not meet the gateway outage")
            _present(pending)
            _race(lambda: alice.mute(channel), lambda: _ok(pending.mark(), "read pending notification"))
            muted = alice.item("Admitted while muted", channel=channel)
            _ok(muted.submit(), "admit muted notification during outage")
            _suppressed(muted, gateway)
            gateway.restore(pending)
            _sent(pending, gateway, retry=True)
            _read(pending, True)
            _read(muted, False)
            _race(lambda: alice.mute(channel, False), lambda: _ok(muted.submit(), "replay during unmute"))
            _ok(muted.submit(), "replay after concurrent unmute")
            _eligible(alice.item("Admitted after unmute", channel=channel), gateway)
            _suppressed(muted, gateway)
            _quiet(gateway, [(muted, 0)], "mute race retroactively dispatched a suppressed item")

            # When two requests actually overlap, either acceptance order is
            # valid. Whatever was chosen must stick after another preference
            # change, and subsequent items must observe that change.
            racing = alice.item("Created concurrently with a channel mute", channel=channel)
            _race(lambda: alice.mute(channel), lambda: _ok(racing.submit(), "accept during mute update"))
            _require(channel in alice.mutes(), "concurrent mute update was lost")
            if _state(_read(racing, False)) == "suppressed":
                expected_calls = 0
            else:
                _sent(racing, gateway)
                expected_calls = gateway.raw(racing)
            alice.mute(channel, False)
            _ok(racing.submit(), "replay after concurrent mute decision")
            _quiet(gateway, [(racing, expected_calls)], "concurrent mute admission decision changed on replay")
            ctx.checkpoint("concurrent_mute_and_delivery")

    def crash_recovery(self, ctx: HttpServiceContext):
        with _push_gateway(ctx) as gateway:
            alice, bob = _User(ctx, "restart-a"), _User(ctx, "restart-b")
            before_commit = alice.item("Accepted before first gateway commit")
            _crash_at_gateway(ctx, gateway, before_commit, "pre_downstream_kill9", committed=0)
            ctx.checkpoint("pre_push_commit")

            after_commit = bob.item("Gateway committed before service heard back")
            _crash_at_gateway(ctx, gateway, after_commit, "post_downstream_pre_ack_kill9", committed=1)
            _read(before_commit, False)
            ctx.checkpoint("post_push_pre_ack")

            during_failure = alice.item("Pending through prolonged gateway outage")
            fault = gateway.inject(during_failure, unavailable=True, fail_once=True)
            _submit_during_fault(during_failure)
            _require(fault.failed.wait(_WAIT), "did not observe gateway failure before SIGKILL")
            _present(during_failure)
            _require(not gateway.committed(during_failure), "failed push prematurely committed")
            ctx.kill()
            gateway.restore(during_failure)
            ctx.restart()
            _present(during_failure)
            _sent(during_failure, gateway, retry=True)
            ctx.checkpoint("retry_after_transient")

            cursor = alice.inbox()["cursor"]
            _ok(alice.clear(cursor), "record device read watermark")
            individually_read = alice.item("Dismissed individually after bulk read", priority="normal")
            unread = alice.item("Left unread after bulk read", priority="normal")
            for item in (individually_read, unread):
                _ok(item.submit(), "admit read recovery test notification")
            _ok(individually_read.mark(), "record individual read")
            ctx.kill()
            ctx.restart()
            view = alice.inbox()
            _require(view["read_through"] == cursor, "read watermark was not durable across SIGKILL")
            for item in before_commit, during_failure, individually_read:
                _read(item, True, view)
            _read(unread, False, view)
            _read(after_commit, False)
            _ok(alice.clear(_present(before_commit, view)["seq"]), "stale clear after restart")
            _read(during_failure, True)
            ctx.checkpoint("read_progress_survives")

            alice.mute("invites")
            quiet_before = alice.item("Accepted while muted before crash", channel="invites")
            _ok(quiet_before.submit(), "admit muted notification before crash")
            _suppressed(quiet_before, gateway)
            ctx.kill()
            ctx.restart()
            _require(alice.mutes() == {"invites"} and not bob.mutes(), "mute preference was not durable or user scoped")
            _read(quiet_before, False)
            quiet_after = alice.item("Accepted while muted after crash", channel="invites")
            _ok(quiet_after.submit(), "admit muted notification after crash")
            _suppressed(quiet_after, gateway)
            alice.mute("invites", False)
            _ok(quiet_before.submit(), "replay a pre-crash muted item after unmute")
            _eligible(alice.item("New notification after recovery and unmute", channel="invites"), gateway)
            _quiet(gateway, [(quiet_before, 0), (quiet_after, 0)], "mute history after SIGKILL")
            ctx.checkpoint("mute_preferences_survive")

            settled = [(item, gateway.raw(item)) for item in (before_commit, after_commit, during_failure)]
            ctx.kill()
            ctx.restart()
            _require(not alice.mutes(), "unmute did not survive SIGKILL")
            _read(unread, False)
            _read(individually_read, True)
            for item, _ in settled:
                _sent(item, gateway)
                _ok(item.submit(), "replay known settled push after SIGKILL")
            _isolation(ctx, gateway, bob, alice, "after_recovery")
            _quiet(gateway, settled, "settled push re-dispatched after restart")
            ctx.checkpoint("post_recovery_isolation")
