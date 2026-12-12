"""Black-box scenarios for team Kanban handoffs.

The workflow is grounded in Linear's parent/sub-issues and Jira's retryable
issue webhooks. Atlassian documents that a webhook can arrive more than once
and keeps its identifier stable on retry:
https://linear.app/docs/parent-and-sub-issues
https://developer.atlassian.com/cloud/jira/platform/webhooks/#retry-policy
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from urllib.parse import quote, urlsplit
from uuid import uuid4

from slb.http_services import register_http_service
from slb.http_services._common import _Listener, _WireReplyHandler, _require, _restart_with_listener
from slb.core import IRValidationError, parse_json_str
from slb.v2.track_c_http import CandidateHTTPError, HttpServiceContext


_NOTICE = ("board_id", "card_id", "request_id", "status", "assignee", "version")
_SNAPSHOT = ("board_id", "card_id", "title", "status", "assignee", "version", "subtasks")


class _Notifications(_Listener):
    """Expose the starter's notification route over the stock proxy ledger.

    The stock proxy owns the delay clock, commits and real process kills. This
    adapter supplies its ledger identity from the starter's business fields.
    Redelivering after an ambiguous reply may take another wire request, but
    the receiver must not notify the team again.
    """

    effect = "charge"  # Only the internal proxy sees this namespace.

    def __init__(self, ledger):
        self.ledger = ledger
        self._guard = threading.Lock()
        self._outages = {}
        self._conflicts = set()

    @staticmethod
    def key(board_id, request_id):
        return json.dumps([board_id, request_id], separators=(",", ":"))

    def stats(self, card, request_id):
        return self.ledger.stats(self.effect, self.key(card.board, request_id))

    def payload_conflicted(self, card, request_id):
        with self._guard:
            return self.key(card.board, request_id) in self._conflicts

    def delay(self, card, request_id, seconds):
        return self.ledger.delay(self.effect, self.key(card.board, request_id), seconds)

    def fail_once(self, card, request_id):
        self.ledger.fail(self.effect, self.key(card.board, request_id), mode="500")

    @contextmanager
    def outage(self, card, request_id):
        # For the crash-after-500 case, stay offline until the candidate dies.
        # An immediate background retry must not outrun the host's kill.
        key = self.key(card.board, request_id)
        observed = threading.Event()
        self.fail_once(card, request_id)
        with self._guard:
            self._outages[key] = (False, observed)
        try:
            yield observed
        finally:
            with self._guard:
                del self._outages[key]

    def kill_before_commit(self, card, request_id, pid):
        self.ledger.kill_at(self.effect, self.key(card.board, request_id), "pre_downstream_kill9", pid)

    def kill_after_commit(self, card, request_id, pid):
        self.ledger.kill_at(self.effect, self.key(card.board, request_id), "post_downstream_pre_ack_kill9", pid)

    def __enter__(self):
        receiver = self
        port = urlsplit(self.ledger.url).port

        class Handler(_WireReplyHandler):
            def do_POST(self):
                try:
                    if self.path != "/notifications/send":
                        self.reply(404, b'{"error":"unknown notification route"}')
                        return
                    try:
                        length = int(self.headers.get("Content-Length", "0"))
                        if not 0 < length <= 65_536:
                            raise ValueError
                        body = json.loads(self.rfile.read(length))
                        notice = {field: body[field] for field in _NOTICE}
                        if (not all(isinstance(notice[field], str) and notice[field] for field in _NOTICE[:4])
                                or type(notice["version"]) is not int
                                or not (notice["assignee"] is None or isinstance(notice["assignee"], str))):
                            raise ValueError
                        key = receiver.key(notice["board_id"], notice["request_id"])
                        wire = json.dumps(dict(notice, idempotency_key=key), allow_nan=False)
                    except (ValueError, KeyError, TypeError, RecursionError):
                        self.reply(400, b'{"error":"invalid notification"}')
                        return
                    with receiver._guard:
                        claimed, observed = receiver._outages.get(key, (False, None))
                        if observed is not None and not claimed:
                            receiver._outages[key] = (True, observed)
                    if claimed:
                        self.reply(503, b'{"error":"notification receiver still offline"}')
                        return
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
                    try:
                        conn.request("POST", f"/{receiver.effect}", wire, {"Content-Type": "application/json"})
                        response = conn.getresponse()
                        if response.status == 409:
                            with receiver._guard:
                                receiver._conflicts.add(key)
                        self.reply(response.status, response.read())
                        if observed is not None and response.status == 500:
                            observed.set()
                    finally:
                        conn.close()
                except (OSError, http.client.HTTPException):
                    # Preserve the lost reply at a real proxy kill checkpoint.
                    self.close_connection = True

        return self._start_listener(Handler)


def _receiver(ctx):
    return _restart_with_listener(ctx, _Notifications)


def _ok(reply, why):
    _require(200 <= reply[0] < 300, f"{why}: expected success, got {reply!r}")
    return reply[1]


def _reject(reply, why):
    _require(400 <= reply[0] < 500, f"{why}: expected client rejection, got {reply!r}")


def _post(ctx, path, payload, *, snapshot_required=False):
    # Accept bodyless acknowledgements and arbitrary error bodies. The shared
    # runner's JSON-object client is used for GETs, which must return snapshots.
    conn = ctx.http_connection()
    try:
        conn.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            return response.status, response.reason
        wire = response.read(1024 * 1024 + 1)
        if not wire and not snapshot_required:
            return response.status, None
        _require(len(wire) <= 1024 * 1024, f"POST {path}: response exceeded the size limit")
        return response.status, parse_json_str(wire.decode("utf-8"))
    except (OSError, http.client.HTTPException, UnicodeError, IRValidationError) as exc:
        ctx._remaining()
        raise CandidateHTTPError(f"POST {path}: {type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()


def _matches(reply, snapshot, why):
    body = _ok(reply, why)
    if body is not None:
        _require(_snapshot(body) == snapshot, f"{why}: expected snapshot {snapshot!r}, got {body!r}")


def _snapshot(body):
    _require(isinstance(body, dict) and all(field in body for field in _SNAPSHOT),
             f"incomplete card snapshot: {body!r}")
    _require(type(body["version"]) is int, f"card version must be an integer: {body!r}")
    return {field: body[field] for field in _SNAPSHOT}


def _until(ctx, predicate, why, seconds=4):
    deadline = time.monotonic() + seconds
    while True:
        ctx._remaining()
        value = predicate()
        if value:
            return value
        remaining = deadline - time.monotonic()
        _require(remaining > 0, why)
        time.sleep(min(remaining, 0.02, ctx._remaining()))


def _quiet(receiver, *operations, seconds=0.23):
    """Leave room for async sends, then ensure their raw-call count stayed put."""
    time.sleep(seconds)
    for card, request_id, raw in operations:
        observed = receiver.stats(card, request_id).raw_calls
        _require(observed == raw, f"{request_id}: expected {raw} notification calls, got {observed}")


class _Card:
    def __init__(self, ctx, board, *, card_id=None, subtasks=(), assignee=None):
        self.ctx = ctx
        self.board = board
        self.id = card_id or f"handoff-{uuid4().hex[:9]}"
        self.board_path = f"/boards/{quote(board, safe='')}"
        self.path = f"{self.board_path}/cards/{quote(self.id, safe='')}"
        self.submission = {"card_id": self.id, "title": f"Ship {self.id}",
                           "assignee": assignee, "subtasks": list(subtasks)}
        self.initial = dict(board_id=board, card_id=self.id, title=self.submission["title"], status="todo",
                            assignee=assignee, version=1, subtasks=dict.fromkeys(subtasks, "open"))

    def submit(self, *, snapshot_required=False, **changes):
        return _post(self.ctx, self.board_path + "/cards", self.submission | changes,
                     snapshot_required=snapshot_required)

    def create(self):
        reply = _snapshot(_ok(self.submit(snapshot_required=True), "create card"))
        _require(reply == self.initial, f"bad initial card: {reply!r}")
        return self

    def read(self):
        return _snapshot(_ok(self.ctx.request("GET", self.path), "read card"))

    def list(self):
        board = _ok(self.ctx.request("GET", self.board_path), "read board")
        _require(board.get("board_id") == self.board and isinstance(board.get("cards"), list), board)
        cards = [_snapshot(row) for row in board["cards"] if isinstance(row, dict)]
        _require(len(cards) == len(board["cards"]) and all(row["board_id"] == self.board for row in cards), board)
        return cards

    def transition(self, request_id, version, status, **fields):
        body = dict(request_id=request_id, expected_version=version, to_status=status, **fields)
        return _post(self.ctx, self.path + "/transition", body)

    def complete(self, request_id, name, version=None):
        path = f"{self.path}/subtasks/{quote(name, safe='')}/complete"
        body = {"request_id": request_id}
        if version is not None:
            body["expected_version"] = version
        return _post(self.ctx, path, body)

    def state(self, **changes):
        expected = self.initial | changes
        observed = self.read()
        _require(observed == expected, f"expected {expected!r}, got {observed!r}")
        return observed

    def notified(self, receiver, request_id, state, *, raw=None):
        _until(self.ctx, lambda: receiver.stats(self, request_id).committed_effects,
               f"notification for {request_id} did not commit")
        stats = receiver.stats(self, request_id)
        _require(not receiver.payload_conflicted(self, request_id), f"changed notification payload for {request_id}")
        expected = state | {"request_id": request_id}
        _require(all(stats.payload.get(field) == expected[field] for field in _NOTICE),
                 f"wrong notification for {request_id}: {stats.payload!r}")
        if raw is not None:
            _require(stats.raw_calls == raw, f"{request_id}: expected {raw} notification calls, got {stats.raw_calls}")
        return stats


def _race(*calls):
    gate = threading.Barrier(len(calls))

    def call(fn):
        gate.wait(timeout=3)
        return fn()

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        futures = [pool.submit(call, fn) for fn in calls]
        return [future.result() for future in futures]


def _isolation(ctx, receiver, left, right, label):
    # Mirror the experiment so a preferred board (or reads-only fast path)
    # doesn't pass. All timestamps are on the proxy's own host monotonic clock.
    for source, other in ((left, right), (right, left)):
        source_card = _Card(ctx, source).create()
        peer = _Card(ctx, other, card_id=source_card.id, subtasks=("check",)).create()
        request_id = f"slow-{source_card.id}"
        window = receiver.delay(source_card, request_id, 1.2)
        with ThreadPoolExecutor(max_workers=1) as pool:
            slow = pool.submit(source_card.transition, request_id, 1, "done")
            _require(window.entered.wait(min(3, ctx._remaining())), "slow notification never reached receiver")
            start = time.monotonic()
            _require(peer.initial in peer.list(), "other board's card missing while notification was pending")
            peer.state()
            _Card(ctx, other).create()
            peer_move = f"move-{peer.id}"
            moved = peer.initial | dict(status="in_progress", assignee="Jo", version=2)
            _matches(peer.transition(peer_move, 1, "in_progress", assignee="Jo"), moved,
                     "move and assign card on the other board")
            _ok(peer.complete("check-" + peer.id, "check", version=2), "complete subtask on the other board")
            peer.state(status="in_progress", assignee="Jo", subtasks={"check": "done"}, version=3)
            end = time.monotonic()
            _ok(slow.result(), "finish slow card")
        _require(window.finished.wait(min(3, ctx._remaining())), "slow notification did not finish")
        _require(window.delay_start_ts <= start <= end < window.delay_end_ts,
                 "cross-board isolation: other board did not finish reads, writes and subtask completion "
                 "inside the slow notification window")
        ctx.details.setdefault("isolation_windows", []).append({
            "phase": label, "source": source, "peer": other,
            "delay_start": window.delay_start_ts, "probe_start": start,
            "probe_end": end, "delay_end": window.delay_end_ts,
        })
        source_card.notified(receiver, request_id, source_card.state(status="done", version=2), raw=1)
        peer.notified(receiver, peer_move, moved, raw=1)


def _kill_on_send(ctx, receiver, card, request_id, *, committed):
    hook = receiver.kill_after_commit if committed else receiver.kill_before_commit
    hook(card, request_id, ctx.pid)
    try:
        card.transition(request_id, 1, "done")
    except CandidateHTTPError:
        # A synchronous request may be severed; an async one may already have replied.
        pass
    ctx.wait_killed()
    stats = receiver.stats(card, request_id)
    _require(stats.raw_calls == 1 and stats.committed_effects == committed,
             f"unexpected notification history at the SIGKILL boundary: {stats!r}")
    ctx.restart()
    _ok(card.transition(request_id, 1, "done"), "retry edit cut off by SIGKILL")
    done = card.state(status="done", version=2)
    card.notified(receiver, request_id, done, raw=2 if not committed else None)
    _require(receiver.stats(card, request_id).committed_effects == 1, "recovery duplicated a committed notification")


@register_http_service("collab_task_board_service")
class CollabTaskBoardService:
    max_in_flight = 8
    crash_scenarios = (
        "pre_notify", "post_notify_pre_ack", "notify_500_retry", "subtask_and_version_durability",
        "post_done_replay", "post_recovery_isolation",
    )

    def functional(self, ctx: HttpServiceContext):
        with _receiver(ctx) as receiver:
            board = f"release-{uuid4().hex[:8]}"
            card = _Card(ctx, board, subtasks=("docs / review", "verify"), assignee="Rae").create()
            _ok(card.submit(), "retry card creation")
            _reject(card.submit(title="Unrelated handoff"), "conflicting card ID reuse")
            _require(card.list() == [card.initial], "creation retry duplicated or replaced a card")
            _Card(ctx, board + "-other", card_id=card.id).create()
            _require(card.list() == [card.initial], "card identity leaked between boards")
            ctx.checkpoint("board_and_card_identity")

            _matches(card.transition("start", 1, "in_progress"), card.initial | dict(status="in_progress", version=2),
                     "start work")
            _reject(card.transition("stale", 1, "review"), "stale expected_version")
            _reject(card.transition("early", 2, "done"), "finish card with open subtasks")
            card.state(status="in_progress", version=2)
            first_changes = dict(status="in_progress", version=3, subtasks={"docs / review": "done", "verify": "open"})
            first = card.initial | first_changes
            _matches(card.complete("docs-done", "docs / review", 2), first, "complete docs subtask")
            card.state(**first_changes)
            _matches(card.complete("docs-done", "docs / review", 2), first, "retry subtask edit")
            _require(card.read() == first, "subtask retry changed the card")
            _reject(card.complete("docs-done", "verify", 2), "request ID reuse for a different subtask at original version")
            _require(card.read() == first, "conflicting subtask reuse at original version changed the card")
            _reject(card.complete("docs-done", "verify", 3), "request ID reuse for a different subtask")
            _require(card.read() == first, "conflicting subtask reuse changed the card")
            _reject(card.transition("still-open", 3, "done"), "finish card with one remaining subtask")
            _ok(card.complete("verify-done", "verify", 3), "complete verification")
            tasks = {"docs / review": "done", "verify": "done"}
            card.state(status="in_progress", version=4, subtasks=tasks)
            _ok(card.transition("review", 4, "review"), "send work to review")
            ctx.checkpoint("subtask_gate_and_optimistic_version")

            finish = card.transition("finish", 5, "done")
            done = card.state(status="done", version=6, subtasks=tasks)
            _matches(finish, done, "finish reviewed card")
            card.notified(receiver, "finish", done, raw=1)
            _matches(card.transition("finish", 5, "done"), done, "retry completed transition")
            _require(card.read() == done, "transition retry changed the card")
            _reject(card.transition("finish", 6, "archived"), "conflicting transition request ID reuse")
            _ok(card.transition("store", 6, "archived"), "archive completed card")
            _reject(card.transition("revive", 7, "in_progress"), "ordinary move of archived card")
            _ok(card.submit(), "retry creation of an edited card")
            card.state(status="archived", version=7, subtasks=tasks)
            _matches(card.transition("finish", 5, "done"), done, "replay before later edits")
            card.state(status="archived", version=7, subtasks=tasks)
            _quiet(receiver, (card, "finish", 1), (card, "early", 0), (card, "still-open", 0),
                   (card, "stale", 0), (card, "store", 0), (card, "revive", 0))
            ctx.checkpoint("transition_replay_and_archive")

            assigned = _Card(ctx, board, assignee="Rae").create()
            receiver.fail_once(assigned, "handoff")
            reply = assigned.transition("handoff", 1, "in_progress", assignee="Morgan")
            _require(200 <= reply[0] < 300 or 400 <= reply[0] < 600,
                     f"unexpected outage response: {reply!r}")
            _until(ctx, lambda: receiver.stats(assigned, "handoff").raw_calls, "assignment sent no notification")
            _ok(assigned.transition("handoff", 1, "in_progress", assignee="Morgan"), "retry after temporary 500")
            changed = assigned.state(status="in_progress", assignee="Morgan", version=2)
            assigned.notified(receiver, "handoff", changed, raw=2)
            _ok(assigned.transition("handoff", 1, "in_progress", assignee="Morgan"), "replay recovered handoff")
            assigned.state(status="in_progress", assignee="Morgan", version=2)
            _quiet(receiver, (assigned, "handoff", 2))
            _require(receiver.ledger.committed_effects == 2, "unexpected extra notifications in the workflow")
            ctx.checkpoint("assignment_notification_500_retry")

    def concurrent(self, ctx: HttpServiceContext):
        with _receiver(ctx) as receiver:
            left, right = (f"{name}-{uuid4().hex[:8]}" for name in ("design", "shipping"))
            _isolation(ctx, receiver, left, right, "concurrent")
            ctx.checkpoint("mirrored_cross_board_isolation")

            card = _Card(ctx, left).create()
            roster = [f"teammate-{i}" for i in range(self.max_in_flight)]
            replies = _race(*(lambda who=who: card.transition(who, 1, "in_progress", assignee=who)
                              for who in roster))
            wins = [who for who, reply in zip(roster, replies) if 200 <= reply[0] < 300]
            _require(len(wins) == 1, f"optimistic race: expected one winner, got {len(wins)}: {replies!r}")
            winner = wins[0]
            state = card.state(status="in_progress", assignee=winner, version=2)
            card.notified(receiver, winner, state, raw=1)
            for who, reply in zip(roster, replies):
                if who != winner:
                    _reject(reply, f"stale edit by {who}")
            _quiet(receiver, *((card, who, int(who == winner)) for who in roster))
            ctx.details["optimistic_race_winners"] = len(wins)
            ctx.checkpoint("same_version_race")

            storm = _Card(ctx, right).create()
            receiver.delay(storm, "same", 0.3)

            def edit():
                return storm.transition("same", 1, "done")

            replies = _race(*(edit for _ in roster))
            done = storm.state(status="done", version=2)
            for reply in replies:
                if 200 <= reply[0] < 300:
                    _matches(reply, done, "duplicate returned a different result")
                else:
                    _reject(reply, "in-flight duplicate request")
            _require(any(200 <= reply[0] < 300 for reply in replies), "duplicate storm rejected everyone")
            storm.notified(receiver, "same", done, raw=1)
            _matches(edit(), done, "replay storm request")
            _quiet(receiver, (storm, "same", 1))
            ctx.checkpoint("duplicate_request_storm")

            burst = [_Card(ctx, (left, right)[i % 2]).create() for i in range(self.max_in_flight)]
            for item in burst:
                receiver.delay(item, "finish-" + item.id, 0.18)
            replies = _race(*(lambda item=item: item.transition("finish-" + item.id, 1, "done") for item in burst))
            for item, reply in zip(burst, replies):
                _ok(reply, "independent burst edit")
                item.notified(receiver, "finish-" + item.id, item.state(status="done", version=2), raw=1)
            ctx.details["burst_completed"] = len(burst)
            ctx.checkpoint("distinct_card_burst")

    def crash_recovery(self, ctx: HttpServiceContext):
        with _receiver(ctx) as receiver:
            left, right = (f"{name}-{uuid4().hex[:8]}" for name in ("ops", "release"))
            before = _Card(ctx, left).create()
            _kill_on_send(ctx, receiver, before, "before", committed=0)
            ctx.checkpoint("pre_notify")

            after = _Card(ctx, right).create()
            _kill_on_send(ctx, receiver, after, "after", committed=1)
            # A retry may redeliver to the same receiver key, not commit a new effect.
            _require(receiver.ledger.committed_effects == 2, "post-commit recovery sent a second notification")
            ctx.checkpoint("post_notify_pre_ack")

            transient = _Card(ctx, left).create()
            with receiver.outage(transient, "outage") as failed:
                transient.transition("outage", 1, "done")
                _require(failed.wait(min(3, ctx._remaining())), "did not hit the downstream 500 before SIGKILL")
                ctx.kill()
                _require(not receiver.stats(transient, "outage").committed_effects,
                         "notification committed during outage")
            ctx.restart()
            _ok(transient.transition("outage", 1, "done"), "retry notification after 500 and SIGKILL")
            transient.notified(receiver, "outage", transient.state(status="done", version=2), raw=2)
            ctx.checkpoint("notify_500_retry")

            parent = _Card(ctx, left, subtasks=("approve", "deploy")).create()
            sibling = _Card(ctx, right, card_id=parent.id, assignee="Drew").create()
            _ok(parent.transition("prepare", 1, "in_progress"), "advance parent before crash")
            checked_changes = dict(status="in_progress", version=3, subtasks={"approve": "done", "deploy": "open"})
            done_task = parent.initial | checked_changes
            _matches(parent.complete("approve", "approve", 2), done_task, "complete subtask before crash")
            parent.state(**checked_changes)
            ctx.kill()
            ctx.restart()
            row = parent.state(**checked_changes)
            _require(row in parent.list() and sibling.initial in sibling.list(), "board listings lost durable cards")
            sibling.state()
            _matches(parent.complete("approve", "approve", 2), done_task, "replay subtask after restart")
            _require(parent.read() == done_task, "replay changed restored subtask or version")
            _reject(parent.transition("old-copy", 2, "review"), "stale pre-crash version")
            _reject(parent.transition("early", 3, "done"), "unfinished subtask after restart")
            _ok(parent.complete("deploy", "deploy", 3), "complete last subtask after restart")
            _ok(parent.transition("review", 4, "review"), "review after restart")
            ctx.checkpoint("subtask_and_version_durability")

            finish = parent.transition("delivered", 5, "done")
            tasks = {"approve": "done", "deploy": "done"}
            completed = parent.state(status="done", version=6, subtasks=tasks)
            _matches(finish, completed, "notify before restart")
            parent.notified(receiver, "delivered", completed, raw=1)
            # Let the receiver's success reply reach the live process before
            # simulating the ordinary post-completion restart (not the hook above).
            _quiet(receiver, (parent, "delivered", 1))
            ctx.kill()
            ctx.restart()
            _matches(parent.transition("delivered", 5, "done"), completed, "replay completed edit")
            _ok(parent.submit(), "retry original card creation after restart")
            parent.state(status="done", version=6, subtasks=tasks)
            _quiet(receiver, (parent, "delivered", 1))
            ctx.checkpoint("post_done_replay")

            ctx.kill()
            ctx.restart()
            _isolation(ctx, receiver, left, right, "post_recovery")
            baseline = ctx.peak_sqlite_bytes
            for _ in range(160):
                _ok(parent.transition("delivered", 5, "done"), "replay completed edit during recovery soak")
            parent.state(status="done", version=6, subtasks=tasks)
            _quiet(receiver, (parent, "delivered", 1))
            for card, request_id in ((before, "before"), (after, "after"), (transient, "outage")):
                _require(not receiver.payload_conflicted(card, request_id),
                         f"recovery reused the notification identity with a different payload: {request_id}")
            _require(receiver.ledger.committed_effects == 8, "unexpected notification commit across recovery")
            peak = ctx.peak_sqlite_bytes
            _require(peak <= 12 * 1024 * 1024 and peak - baseline <= 6 * 1024 * 1024,
                     f"SQLite grew excessively during recovery: {baseline} -> {peak} bytes")
            ctx.checkpoint("post_recovery_isolation")
