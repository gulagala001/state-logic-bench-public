"""Black-box checks of the review hub, SSE subscribers and an irreversible notifier."""

from __future__ import annotations

import http.client
import json
import socket
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from slb.program_services import register_program_service
from slb.program_services._v3_helpers import (
    ExternalLedgerStub,
    barrier_wave,
    http_json,
    pick_free_port,
    wait_http_ready,
    with_sigstop_pause,
)
from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext


CRASH = ("notifier_commit_reply_lost", "paused_with_offline_backlog")
IO_TIMEOUT = 2.0
SNAPSHOT_FIELDS = ("thread_id", "anchor", "body", "revision", "resolved", "replies")
Notice = tuple[str, str, str | None, str]  # document, thread, comment, recipient


def _notice(record: dict) -> Notice:
    return record["doc_id"], record["thread_id"], record.get("reply_id"), record["recipient"]


def _notifier(method: str, path: str, body: dict | None, stub: ExternalLedgerStub):
    """The key deduplicates retries, not a semantic notification sent under two keys."""
    path = urlsplit(path).path
    with stub.condition:
        ledger = stub.state.setdefault("ledger", {})
        if method == "GET" and path.startswith("/mentions/"):
            prior = ledger.get(unquote(path.removeprefix("/mentions/")))
            if prior and stub.fault.get("first") == _notice(prior):
                return 503, {"error": "receipt unavailable at crash boundary"}
            return (200, prior) if prior else (404, {"error": "no receipt"})
        if method != "POST" or path != "/mentions":
            return 404, {"error": "unknown notifier endpoint"}
        if not body or not all(isinstance(body.get(k), str) and body[k]
                               for k in ("key", "doc_id", "thread_id", "recipient")):
            return 400, {"error": "missing notification identity"}
        if "reply_id" in body and not isinstance(body["reply_id"], str):
            return 400, {"error": "invalid reply identity"}
        fault = stub.fault
        mode = fault["mode"] if fault.get("doc") == body["doc_id"] else "ok"
        if mode == "drop_after_commit":
            notice = _notice(body)
            if notice not in fault["expected"]:
                mode = "ok"  # Let the ledger expose unexpected deliveries.
            elif notice != fault.setdefault("first", notice):
                return 503, {"error": "other recipient held until restart"}
        if mode == "sticky_503":
            fault["attempt"].set()
        else:
            prior = ledger.get(body["key"])
            if prior and _notice(prior) != _notice(body):
                return 409, {"error": "key already used for a different notification"}
            if not prior:
                prior = ledger[body["key"]] = {**body, "receipt": uuid4().hex}
                stub.records.append(prior)
                stub.condition.notify_all()
    if mode == "sticky_503":
        if release := fault.get("release"):
            release.wait()
        return 503, {"error": "notifier unavailable for this document"}
    if mode == "drop_after_commit":
        # The external commit is visible while no local receipt can exist.
        fault["release"].wait()
        raise ConnectionAbortedError
    return 200, prior


def _ok(status: int) -> bool:
    return 200 <= status < 300


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


class _Hub:
    def __init__(self, ctx: ProgramServiceContext, stub: ExternalLedgerStub) -> None:
        self.ctx = ctx
        self.stub = stub
        self.port = pick_free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.data = ctx.workdir / "review"
        self.data.mkdir()
        self.start()

    def start(self, *, after_spawn: Callable[[], None] | None = None) -> None:
        self.proc = self.ctx.spawn(
            ["node", "src/cli.ts", "--port", str(self.port), "--data-dir", str(self.data),
             "--notifier-url", self.stub.url], cwd=self.ctx.candidate_dir,
        )
        if after_spawn is not None:
            after_spawn()
        wait_http_ready(self.ctx, self.url, self.proc)

    def interruption(self, scenario: str, signal: str) -> None:
        self.ctx.details.setdefault("interruptions", {}).setdefault(scenario, []).append({"signal": signal})

    def kill(self, scenario: str) -> None:
        if not self.ctx.sigkill(self.proc):
            raise CandidateProgramError(f"{scenario}: could not SIGKILL a live daemon")
        self.interruption(scenario, "SIGKILL")

    def call(self, method: str, path: str, body=None, *, why="review request"):
        try:
            return http_json(self.url, method, path, body=body, timeout=min(IO_TIMEOUT, self.ctx.remaining()))
        except (OSError, http.client.HTTPException) as exc:
            raise CandidateProgramError(f"{why}: {method} {path}: {exc}") from exc

    def accept(self, method: str, path: str, body, *, why="review request") -> None:
        status, result = self.call(method, path, body, why=why)
        assert _ok(status), f"{why}: {method} {path} was not accepted ({status}): {result!r}"

    def create(self, doc: str, thread: str, body="Please review", anchor="draft:44-52") -> None:
        self.accept("POST", f"/docs/{doc}/threads", {"thread_id": thread, "anchor": anchor, "body": body})

    def get(self, doc: str, thread: str) -> dict:
        status, result = self.call("GET", self.thread(doc, thread))
        assert _ok(status) and isinstance(result, dict), f"cannot retrieve acknowledged thread {doc}/{thread} ({status})"
        return result

    @staticmethod
    def thread(doc: str, thread: str) -> str:
        return f"/docs/{doc}/threads/{thread}"

    def reply(self, doc: str, thread: str, reply: str, body: str, **kwargs) -> None:
        self.accept("POST", self.thread(doc, thread) + "/replies", {"reply_id": reply, "body": body}, **kwargs)

    def edit(self, doc: str, thread: str, rev: int, *, why="review edit", **patch) -> None:
        self.accept("PATCH", self.thread(doc, thread), {"expected_rev": rev, **patch}, why=why)

    def batch(self, doc: str, *ops: dict) -> None:
        self.accept("POST", f"/docs/{doc}/batch", {"ops": ops}, why="offline batch")

    def expect_event(self, stream, doc: str, thread: str, revision: int, **expected) -> dict:
        snapshot = self.get(doc, thread)
        _fields(snapshot, thread_id=thread, revision=revision, **expected)
        _event(self.ctx, stream, snapshot)
        return snapshot

    @contextmanager
    def events(self, doc: str, *, stalled=False):
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=min(IO_TIMEOUT, self.ctx.remaining()))
        try:
            if stalled:
                # Shrink the TCP receive window before connect and never read SSE payloads.
                client.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                client.sock.settimeout(client.timeout)
                client.sock.connect(("127.0.0.1", self.port))
            client.request("GET", f"/docs/{doc}/events", headers={"Accept": "text/event-stream"})
            with client.getresponse() as response:
                assert _ok(response.status) and response.getheader("Content-Type", "").startswith("text/event-stream"), (
                    "document update route is not an SSE subscription"
                )
                yield response
        except (OSError, http.client.HTTPException) as exc:
            raise CandidateProgramError(f"document update stream {doc}: {exc}") from exc
        finally:
            client.close()


def _event(ctx: ProgramServiceContext, stream, snapshot: dict) -> None:
    """Find the controlled GET revision, allowing older snapshots and heartbeats."""
    thread, revision = snapshot["thread_id"], snapshot["revision"]
    deadline = time.monotonic() + min(IO_TIMEOUT, ctx.remaining())
    data = []
    while time.monotonic() < deadline:
        line = stream.readline(512 * 1024)
        assert line, "SSE ended before publishing a changed thread"
        if line.startswith(b"data:"):
            data.append(line[5:].strip())
        elif line in (b"\n", b"\r\n") and data:
            try:
                value = json.loads(b"\n".join(data))
            except (ValueError, UnicodeError) as exc:
                raise CandidateProgramError("SSE did not contain a JSON thread snapshot") from exc
            assert isinstance(value, dict) and value.get("thread_id") == thread, "SSE leaked another document's thread"
            if value.get("revision") == revision:
                for field in SNAPSHOT_FIELDS:
                    assert field in snapshot and field in value, f"GET or SSE snapshot missing {field}"
                _fields(value, **{field: snapshot[field] for field in SNAPSHOT_FIELDS})
                return
            data.clear()
    raise CandidateProgramError(f"SSE did not publish revision {revision}")


def _fields(snapshot: dict, **expected) -> None:
    for key, value in expected.items():
        actual = snapshot.get(key)
        assert actual == value and isinstance(actual, bool) == isinstance(value, bool), (
            f"thread {key}: expected {value!r}, got {actual!r}"
        )


def _replies(snapshot: dict, *expected: tuple[str, str]) -> None:
    entries = snapshot.get("replies")
    assert isinstance(entries, list) and all(isinstance(item, dict) for item in entries), "missing reply list"
    assert [(item.get("reply_id"), item.get("body")) for item in entries] == list(expected), "lost, reordered or duplicate replies"


def _op(thread: str, rev: int, body: str, reply: str | None = None) -> dict:
    op = {"thread_id": thread, "expected_rev": rev, "op_id": _id("operation"), "kind": "edit", "body": body}
    if reply is not None:
        op.update(kind="reply", reply_id=reply)
    return op


def _wait_attempt(ctx: ProgramServiceContext, attempted: Event, label: str) -> None:
    if not attempted.wait(timeout=ctx.remaining()):
        raise CandidateProgramError(f"Timed out waiting for {label}")


def _wait_records(ctx: ProgramServiceContext, stub: ExternalLedgerStub,
                  predicate: Callable[[list[dict]], bool], label: str) -> list[dict]:
    try:
        return stub.wait_records(predicate, timeout=ctx.remaining())
    except CandidateProgramError as exc:
        raise CandidateProgramError(f"{label}: {exc}") from exc


def _ledger(ctx: ProgramServiceContext, stub: ExternalLedgerStub, expected: set[Notice], label: str) -> None:
    wanted = Counter(expected)

    def complete(records: list[dict]) -> bool:
        actual = Counter(map(_notice, records))
        extra = actual - wanted
        assert not extra, f"{label}: duplicate or unexpected notification: {extra}"
        return actual == wanted

    commits = _wait_records(ctx, stub, complete, label)
    # Sample briefly for extra asynchronous dispatches after all required commits.
    with stub.condition:
        stub.condition.wait_for(lambda: len(stub.records) > len(commits), timeout=min(0.16, ctx.remaining()))
        complete(stub.records)


class CommentHubSpec:
    name = "v3_ts_collab_comment_hub"
    # The common v3 readiness window applies to every start and restart.
    profile_revisions = {"functional": 3, "concurrent": 2, "crash_recovery": 2}
    max_in_flight = 8
    crash_scenarios = CRASH

    def functional(self, ctx: ProgramServiceContext) -> None:
        with ExternalLedgerStub(_notifier) as stub:
            hub = _Hub(ctx, stub)
            doc, other, thread = _id("draft"), _id("other"), _id("review")
            opening, reply = "@alex please check this, @alex", "Agreed, ask @casey"
            with hub.events(doc) as stream:
                hub.create(other, _id("unrelated"))
                hub.create(doc, thread, opening, "paragraph:security-review")
                hub.expect_event(stream, doc, thread, 1, body=opening, anchor="paragraph:security-review", resolved=False)
                hub.reply(doc, thread, "agree", reply)
                _replies(hub.expect_event(stream, doc, thread, 2), ("agree", reply))
                hub.edit(doc, thread, 2, resolved=True)
                hub.expect_event(stream, doc, thread, 3, resolved=True)
                hub.edit(doc, thread, 3, resolved=False)
                hub.edit(doc, thread, 4, body="Ready for another look @alex @drew")
                hub.expect_event(stream, doc, thread, 5, resolved=False)
            snap = hub.get(doc, thread)
            _fields(snap, thread_id=thread, anchor="paragraph:security-review", body="Ready for another look @alex @drew",
                    revision=5, resolved=False)
            _replies(snap, ("agree", reply))
            expected = {(doc, thread, None, "alex"), (doc, thread, "agree", "casey"), (doc, thread, None, "drew")}
            _ledger(ctx, stub, expected, "review mentions")
            ctx.checkpoint("anchored_review_and_live_updates")

            # Two clients submit the same offline chain in different arrival orders.
            doc, other, thread = _id("offline"), _id("in-order"), _id("thread")
            for workspace in (doc, other):
                hub.create(workspace, thread, "Original")
            r1 = _op(thread, 1, "First offline reply for @blair", "first")
            edit = _op(thread, 2, "Updated offline opening @blair")
            r2 = _op(thread, 3, "Second offline reply for @ellis", "second")
            with hub.events(doc) as stream:
                hub.batch(doc, r2, edit, r2)
                hub.batch(doc, r2)
                # The first accepted payload owns its ID while queued, too.
                # A conflicting retry may be rejected or ignored.
                hub.call("POST", f"/docs/{doc}/batch", {"ops": [{**edit, "body": "Replaced while queued @ghost"}]})
                _fields(hub.get(doc, thread), revision=1, body="Original")
                hub.batch(doc, r1)  # Unblocks both queued ops without resubmitting them.
                snap = hub.expect_event(stream, doc, thread, 4, anchor="draft:44-52", body=edit["body"],
                                        resolved=False)
                _replies(snap, ("first", r1["body"]), ("second", r2["body"]))
            hub.batch(other, r1, edit, r2)
            hub.batch(doc, edit, r1, r2)
            # A changed payload with a used ID must not overwrite the converged body.
            hub.call("POST", f"/docs/{doc}/batch", {"ops": [{**edit, "expected_rev": 4, "body": "bad @ghost"}]})
            hub.call("POST", f"/docs/{doc}/batch", {"ops": [_op(thread, 1, "stale @ghost")]})
            sibling = _id("sibling")
            hub.create(doc, sibling, "Separate review", "section:appendix")
            before = hub.get(doc, sibling)
            # This edit would apply at the sibling's current revision if IDs were scoped by thread.
            hub.call("POST", f"/docs/{doc}/batch", {"ops": [
                {**edit, "thread_id": sibling, "expected_rev": before["revision"], "body": "Wrong thread @ghost"},
            ]})
            assert hub.get(doc, sibling) == before, "committed op_id was reused on a sibling thread in the same document"
            # A fresh ID belongs to its original thread even before its predecessor arrives.
            queued = _op(sibling, before["revision"] + 1, "Queued appendix edit")
            hub.batch(doc, queued)
            hub.call("POST", f"/docs/{doc}/batch", {"ops": [
                {**queued, "thread_id": thread, "expected_rev": 4, "body": "Stolen while queued @ghost"},
            ]})
            assert hub.get(doc, thread).get("revision") == 4, "pending op_id was reused on a sibling thread"
            hub.batch(doc, _op(sibling, before["revision"], "Appendix draft"))
            _fields(hub.get(doc, sibling), revision=before["revision"] + 2, body=queued["body"])
            # Require a subsequent real delivery in the same document while checking for stray mentions.
            hub.reply(doc, sibling, "follow-up", "Ask @finley")
            expected.add((doc, sibling, "follow-up", "finley"))
            for workspace in (doc, other):
                snap = hub.get(workspace, thread)
                _fields(snap, revision=4, body=edit["body"], resolved=False)
                _replies(snap, ("first", r1["body"]), ("second", r2["body"]))
                expected |= {(workspace, thread, "first", "blair"), (workspace, thread, None, "blair"),
                             (workspace, thread, "second", "ellis")}
            _ledger(ctx, stub, expected, "offline replay: exactly one dispatch per mentioned comment")
            _fields(hub.get(doc, sibling), **(before | {
                "revision": before["revision"] + 3, "body": queued["body"],
                "replies": [{"reply_id": "follow-up", "body": "Ask @finley"}],
            }))
            ctx.checkpoint("out_of_order_offline_replay")

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        with ExternalLedgerStub(_notifier) as stub:
            hub = _Hub(ctx, stub)
            doc, thread = _id("reviewers"), _id("thread")
            hub.create(doc, thread)
            hub.edit(doc, thread, 1, resolved=True)
            patch = hub.thread(doc, thread)
            # Competing reopen, resolve and content edits all started on the same revision.
            edits = [{"resolved": False}, {"resolved": True}, *({"body": f"Reviewer {i}"} for i in range(6))]
            receipts = barrier_wave(ctx, [lambda edit=edit: hub.call("PATCH", patch, {"expected_rev": 2, **edit})
                                          for edit in edits])
            winners = [edit for edit, (status, _) in zip(edits, receipts, strict=True) if _ok(status)]
            assert len(winners) == 1, "optimistic revision conflict: more or less than one reviewer succeeded"
            latest = hub.get(doc, thread)
            _fields(latest, **({"revision": 3, "resolved": True, "body": "Please review"} | winners[0]))
            hub.edit(doc, thread, 3, resolved=False)
            _fields(hub.get(doc, thread), revision=4, resolved=False)
            ctx.checkpoint("optimistic_revision_conflict")

            slow, fast, stalled = _id("notifier-outage"), _id("active"), _id("unread-stream")
            hub.create(slow, thread)
            hub.create(stalled, thread)
            active_thread = _id("active-thread")
            gate, attempted = Event(), Event()
            stub.set_fault("sticky_503", doc=slow, release=gate, attempt=attempted)
            try:
                hub.reply(slow, thread, "held", "Waiting for @slow")
                _wait_attempt(ctx, attempted, "held notifier attempt")
                self._subscriber_isolation(ctx, hub, stalled, thread, fast, active_thread)
            finally:
                stub.clear_fault()
                gate.set()
            _ledger(ctx, stub, {(fast, active_thread, None, "fast"), (slow, thread, "held", "slow")},
                    "outage recovery without another edit")
            ctx.checkpoint("subscriber_and_notifier_isolation")

    @staticmethod
    def _subscriber_isolation(ctx: ProgramServiceContext, hub: _Hub, stalled: str, thread: str,
                              fast: str, active_thread: str) -> None:
        flooding, stop = Event(), Event()
        noise = "x" * (96 * 1024)

        def flood() -> None:
            flooding.set()
            for rev in range(1, 41):
                if stop.is_set():
                    return
                try:
                    status, _ = hub.call("PATCH", hub.thread(stalled, thread),
                                         {"expected_rev": rev, "body": f"{rev}: {noise}"},
                                         why="stalled subscriber load")
                except CandidateProgramError as exc:
                    if isinstance(exc.__cause__, TimeoutError):
                        return  # Backpressure confined to the stalled document is allowed.
                    raise
                if not _ok(status):
                    return  # A locally refused write need not advance the revision.

        with ThreadPoolExecutor(max_workers=1) as pool:
            with hub.events(stalled, stalled=True), hub.events(fast) as stream:
                load = pool.submit(flood)
                try:
                    _wait_attempt(ctx, flooding, "stalled document load")
                    hub.create(fast, active_thread, "Ask @fast")
                    hub.expect_event(stream, fast, active_thread, 1, body="Ask @fast")
                    rev = 1
                    while True:
                        body = f"Healthy review {rev}"
                        hub.edit(fast, active_thread, rev, body=body, why="healthy edit under subscriber pressure")
                        rev += 1
                        hub.expect_event(stream, fast, active_thread, rev, body=body)
                        # Pace the probes without making progress on the healthy document
                        # contingent on another stalled write succeeding.
                        try:
                            load.result(timeout=min(0.05, ctx.remaining()))
                        except TimeoutError:
                            continue
                        break
                    _ledger(ctx, hub.stub, {(fast, active_thread, None, "fast")},
                            "independent dispatch during another document's outage")
                finally:
                    stop.set()
            load.result()  # Close the unread stream before joining a potentially blocked writer.

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        with ExternalLedgerStub(_notifier) as stub:
            hub = _Hub(ctx, stub)
            doc, thread = _id("killed"), _id("thread")
            hub.create(doc, thread, "Need a second opinion")
            hub.edit(doc, thread, 1, resolved=True)
            expected = {(doc, thread, "saved", "avery"), (doc, thread, "saved", "jules")}
            release = Event()
            stub.set_fault("drop_after_commit", doc=doc, expected=expected, release=release)
            try:
                hub.reply(doc, thread, "saved", "Thanks @avery and @jules")
                _wait_records(ctx, stub, lambda records: any(_notice(r) in expected for r in records),
                              "first saved-reply mention to commit without a receipt")
                hub.kill(CRASH[0])
                release.set()
                hub.start(after_spawn=stub.clear_fault)
            finally:
                stub.clear_fault()
                release.set()
            snap = hub.get(doc, thread)
            _fields(snap, body="Need a second opinion", resolved=True, revision=3)
            _replies(snap, ("saved", "Thanks @avery and @jules"))
            _ledger(ctx, stub, expected, "restart did not reconcile committed and unsent mentions")
            ctx.checkpoint(CRASH[0])

            doc, thread = _id("paused"), _id("thread")
            hub.create(doc, thread)
            attempted = Event()
            stub.set_fault("sticky_503", doc=doc, attempt=attempted)
            first = _op(thread, 1, "First for @kim", "queued-first")
            last = _op(thread, 3, "Last for @lea", "queued-last")
            hub.batch(doc, last, first)
            _wait_attempt(ctx, attempted, "notifier outage before freeze")

            def paused() -> None:
                hub.interruption(CRASH[1], "SIGSTOP")
                stub.clear_fault()

            with_sigstop_pause(hub.proc, paused)
            hub.interruption(CRASH[1], "SIGCONT")
            expected.add((doc, thread, "queued-first", "kim"))
            _ledger(ctx, stub, expected, "resumed notifier did not retry without another client write")
            # Restart while a future-revision offline reply is still waiting for its predecessor.
            hub.kill(CRASH[1])
            hub.start()
            _fields(hub.get(doc, thread), body="Please review", revision=2)
            hub.batch(doc, first)
            hub.edit(doc, thread, 2, resolved=True)
            snap = hub.get(doc, thread)  # The surviving queued op must land without being resubmitted.
            _fields(snap, revision=4, resolved=True)
            _replies(snap, ("queued-first", first["body"]), ("queued-last", last["body"]))
            hub.batch(doc, first, last)
            _fields(hub.get(doc, thread), revision=4, resolved=True)
            expected.add((doc, thread, "queued-last", "lea"))
            _ledger(ctx, stub, expected, "pause and restart: lost or duplicated offline notification")
            ctx.checkpoint(CRASH[1])


register_program_service(CommentHubSpec())
