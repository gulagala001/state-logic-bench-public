"""Black-box checks for a durable batch queue.

Celery #5935 (https://github.com/celery/celery/issues/5935) illustrates the
real failure mode behind lease fencing: work can be redelivered after a
visibility timeout even though the original worker is still running.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urlsplit
from uuid import uuid4

from slb.http_services import register_http_service
from slb.http_services._common import _Listener, _WireReplyHandler, _require, _restart_with_listener
from slb.v2.track_c_http import CandidateHTTPError, HttpServiceContext


class _CallbackReceiver(_Listener):
    """Expose the starter's callback endpoint over the stock proxy ledger.

    The receiver de-duplicates committed effects by job identity. A SIGKILL
    before receipt can require another wire request; this is different from
    committing another effect. No client idempotency header is required.
    """

    effect = "charge"  # Internal proxy namespace; never exposed to the candidate.

    def __init__(self, ledger):
        self.ledger = ledger

    def stats(self, job):
        return self.ledger.stats(self.effect, job.id)

    def delay(self, job, seconds):
        return self.ledger.delay(self.effect, job.id, seconds)

    def fail_once(self, job):
        self.ledger.fail(self.effect, job.id, mode="500")

    def kill_before_commit(self, job, pid):
        self.ledger.kill_at(self.effect, job.id, "pre_downstream_kill9", pid)

    def kill_after_commit(self, job, pid):
        self.ledger.kill_at(self.effect, job.id, "post_downstream_pre_ack_kill9", pid)

    def __enter__(self):
        port = urlsplit(self.ledger.url).port
        effect = self.effect

        class Handler(_WireReplyHandler):
            def do_POST(self):
                try:
                    if self.path != "/callbacks/job_done":
                        self.reply(404, b'{"error":"unknown callback route"}')
                        return
                    try:
                        size = int(self.headers.get("Content-Length", 0))
                        if not 0 < size <= 1024 * 1024:
                            raise ValueError("invalid callback size")
                        body = json.loads(self.rfile.read(size))
                        if not isinstance(body, dict) or not all(
                            isinstance(body.get(key), str) and body[key]
                            for key in ("job_id", "queue", "status")
                        ):
                            raise ValueError("invalid callback")
                        # Forward only outcome data, not transport metadata or
                        # incidental extra snapshot fields such as attempts.
                        payload = {key: body.get(key) for key in ("job_id", "queue", "status", "result", "error")}
                        payload["idempotency_key"] = body["job_id"]
                        wire = json.dumps(payload, allow_nan=False)
                    except (ValueError, RecursionError):
                        self.reply(400, b'{"error":"invalid callback payload"}')
                        return
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
                    try:
                        conn.request("POST", f"/{effect}", wire, {"Content-Type": "application/json"})
                        response = conn.getresponse()
                        self.reply(response.status, response.read())
                    finally:
                        conn.close()
                except (OSError, http.client.HTTPException):
                    # In particular, a gateway crash hook cuts off the response.
                    self.close_connection = True

        return self._start_listener(Handler)


def _receiver(ctx):
    return _restart_with_listener(ctx, _CallbackReceiver)


def _success(reply, why):
    _require(200 <= reply[0] < 300, f"{why}: expected success, got {reply!r}")
    return reply[1]


def _rejected(reply, why):
    _require(400 <= reply[0] < 500, f"{why}: expected client rejection, got {reply!r}")


def _no_server_error(reply, why):
    status = reply[0]
    _require(200 <= status < 300 or 400 <= status < 500,
             f"{why}: expected success or client rejection, got {reply!r}")


def _post(ctx, path, body, *, snapshot=False):
    # Only successful claims need their response body to identify the winner.
    # Bodyless acknowledgements and rejections are fine for other mutations.
    conn = ctx.http_connection()
    try:
        conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if snapshot and 200 <= response.status < 300:
            limit = 1024 * 1024
            wire = response.read(limit + 1)
            _require(len(wire) <= limit, f"POST {path}: claim snapshot too large")
            payload = json.loads(wire)
            _require(isinstance(payload, dict), f"POST {path}: expected a claim snapshot")
            return response.status, payload
        return response.status, response.reason
    except (OSError, http.client.HTTPException, ValueError, RecursionError) as exc:
        ctx._remaining()
        raise CandidateHTTPError(f"POST {path}: {type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()


def _until(ctx, predicate, message, *, deadline=None):
    limit = time.monotonic() + 4 if deadline is None else deadline
    while True:
        ctx._remaining()
        value = predicate()
        if value:
            return value
        remaining = limit - time.monotonic()
        _require(remaining > 0, message)
        time.sleep(min(0.02, remaining, ctx._remaining()))


def _phase(value):
    name = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    return {"canceled": "cancelled", "dead_lettered": "dead_letter", "running": "leased",
            "pending": "queued", "done": "completed"}.get(name, name)


class _Queue:
    def __init__(self, ctx, name):
        self.ctx = ctx
        self.name = f"{name}-{uuid4().hex[:8]}"
        self.path = f"/queues/{quote(self.name, safe='')}"

    def job(self, *, attempts=3, payload=None):
        return _Job(self, attempts, payload if payload is not None else {"format": "csv", "report": "usage"})

    def claim(self, worker, seconds=15):
        return _post(self.ctx, f"{self.path}/claim", {"worker_id": worker, "lease_seconds": seconds}, snapshot=True)

    def empty(self, why):
        _require(_claim_body(self.claim("idle-worker"), why) is None, f"{why}: unexpected runnable job")


def _claim_body(reply, why):
    body = _success(reply, why)
    claimed = body.get("job", body)
    _require(claimed is None or isinstance(claimed, dict), f"{why}: invalid claim snapshot {body!r}")
    return claimed


class _Job:
    def __init__(self, queue, attempts, payload):
        self.queue = queue
        self.ctx = queue.ctx
        self.id = uuid4().hex
        self.body = {"job_id": self.id, "payload": payload, "max_attempts": attempts}
        self.path = f"/jobs/{quote(self.id, safe='')}"
        self.result = {"artifact": f"exports/{self.id}.csv", "rows": 27}

    def enqueue(self, *, queue=None, **changes):
        target = queue or self.queue
        return _post(self.ctx, f"{target.path}/jobs", self.body | changes)

    def read(self):
        row = _success(self.ctx.request("GET", self.path), "read job snapshot")
        _require(row.get("job_id") == self.id and row.get("queue") == self.queue.name,
                 f"incorrect job identity in snapshot: {row!r}")
        return row

    def state(self, expected, *, attempts=None):
        row = self.read()
        _require(_phase(row.get("status")) == expected, f"expected {expected} job, got {row!r}")
        if attempts is not None:
            _require(row.get("attempts") == attempts, f"expected {attempts} attempts, got {row!r}")
        return row

    def token(self, row, attempts, why):
        _require(isinstance(row, dict) and row.get("job_id") == self.id and row.get("queue") == self.queue.name
                 and _phase(row.get("status")) == "leased" and row.get("attempts") == attempts,
                 f"{why}: wrong lease snapshot {row!r}")
        _require(row.get("payload") == self.body["payload"], f"{why}: worker did not receive the job payload")
        token = row.get("lease_token")
        _require(isinstance(token, str) and token, f"{why}: missing lease token")
        return token

    def claim(self, worker, *, seconds=15, attempts=1):
        return self.token(_claim_body(self.queue.claim(worker, seconds), "claim job"), attempts, "claim job")

    def action(self, action, **body):
        return _post(self.ctx, f"{self.path}/{action}", body)

    def heartbeat(self, token, seconds):
        return self.action("heartbeat", lease_token=token, lease_seconds=seconds)

    def complete(self, token):
        return self.action("complete", lease_token=token, result=self.result)

    def fail(self, token, error="worker lost network access"):
        return self.action("fail", lease_token=token, error=error)

    def expect_callback(self, receiver, *, status="completed", error=None, deadline=None, raw=None):
        def committed():
            stats = receiver.stats(self)
            return stats if stats.committed_effects else None

        stats = _until(self.ctx, committed, f"{status} job never notified the callback receiver", deadline=deadline)
        data = stats.payload
        _require(stats.committed_effects == 1 and data["job_id"] == self.id and data["queue"] == self.queue.name
                 and _phase(data["status"]) == status, f"unexpected callback outcome: {stats!r}")
        if status == "completed":
            _require(data["result"] == self.result, f"callback lost job result: {data!r}")
        if error is not None:
            _require(data["error"] == error, f"callback lost job error: {data!r}")
        if raw is not None:
            _require(stats.raw_calls == raw, f"callback was repeated or missed: {stats!r}")
        return stats

    def finished(self, receiver, **kwargs):
        row = self.state("completed")
        _require(row.get("result") == self.result, f"completion lost result: {row!r}")
        return self.expect_callback(receiver, **kwargs)


def _accept_and_claim(job, *, seconds=15):
    _success(job.enqueue(), "enqueue job")
    return job.claim("first-worker", seconds=seconds)


def _reclaim(job, *, attempts):
    def next_claim():
        return _claim_body(job.queue.claim("replacement-worker"), "reclaim expired lease")

    row = _until(job.ctx, next_claim, "expired lease did not become claimable")
    return job.token(row, attempts, "reclaim expired lease")


def _race(*actions):
    ready = threading.Barrier(len(actions))

    def run(action):
        ready.wait(timeout=4)
        return action()

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        return list(pool.map(run, actions))


def _isolation(ctx, receiver, left, right, label):
    slow, fast = left.job(), right.job()
    token = _accept_and_claim(slow)
    window = receiver.delay(slow, 1.2)
    with ThreadPoolExecutor(max_workers=1) as pool:
        completion = pool.submit(slow.complete, token)
        _require(window.entered.wait(5), "slow callback did not reach the receiver")
        start = time.monotonic()
        try:
            _success(fast.enqueue(), "enqueue behind unrelated callback")
            enqueued = time.monotonic()
            fast_token = fast.claim("independent-worker")
            claimed = time.monotonic()
            _success(fast.complete(fast_token), "complete behind unrelated callback")
            completed = time.monotonic()
            fast.finished(receiver, deadline=window.delay_start_ts + 1.2, raw=1)
            notified = time.monotonic()
        except (AssertionError, CandidateHTTPError) as exc:
            raise AssertionError(f"cross-queue isolation ({label}): {exc}") from exc
        _require(window.finished.wait(5), "downstream did not finish its delay")
        _success(completion.result(), "complete the delayed job")
    _require(window.delay_start_ts <= start <= enqueued <= claimed <= completed <= notified < window.delay_end_ts,
             f"cross-queue isolation ({label}): unrelated work did not finish inside the slow callback window")
    slow.finished(receiver, raw=1)
    ctx.details.setdefault("isolation", {})[label] = {
        "enqueue_seconds": round(enqueued - start, 4),
        "claim_seconds": round(claimed - start, 4),
        "complete_seconds": round(completed - start, 4),
        "notification_seconds": round(notified - start, 4),
        "delay_seconds": round(window.delay_end_ts - window.delay_start_ts, 4),
    }


def _crash_in_callback(ctx, receiver, job, *, committed, transient=False):
    token = _accept_and_claim(job)
    if transient:
        receiver.fail_once(job)
    if committed:
        receiver.kill_after_commit(job, ctx.pid)
    else:
        receiver.kill_before_commit(job, ctx.pid)
    try:
        response = job.complete(token)
        if not transient:
            _success(response, "accept completion before callback crash")
        else:
            _require(200 <= response[0] < 300 or 500 <= response[0] < 600,
                     f"callback failure was treated as an invalid completion: {response!r}")
    except CandidateHTTPError:
        pass  # A synchronous client's connection may be lost at the kill point.
    ctx.wait_killed()
    stats = receiver.stats(job)
    _require(stats.committed_effects == committed and stats.raw_calls == 1 + int(transient),
             f"kill did not hit the intended callback boundary: {stats!r}")
    ctx.restart()
    probe_status, probe_body = ctx.request("GET", job.path)
    already_completed = (
        200 <= probe_status < 300
        and isinstance(probe_body, dict)
        and _phase(probe_body.get("status")) == "completed"
        and probe_body.get("result") == job.result
    )
    if already_completed:
        # Durable outbox designs commit completion before SIGKILL and recover the
        # owed callback independently on restart. Verify that recovery first so a
        # lossy server cannot recreate state from the worker's retry, then accept
        # either 2xx (idempotent snapshot) or 409 (inactive lease) on exact replay.
        job.finished(receiver)
        reply = job.complete(token)
        _require(
            200 <= reply[0] < 300 or reply[0] == 409,
            f"retry the same completion after SIGKILL: expected 2xx or 409, got {reply[:2]!r}",
        )
        job.queue.empty("completed job must not become claimable after SIGKILL")
        return job.finished(receiver)
    _success(job.complete(token), "retry the same completion after SIGKILL")
    return job.finished(receiver)


@register_http_service("batch_job_queue_service")
class BatchJobQueueService:
    max_in_flight = 8
    crash_scenarios = (
        "pre_callback", "post_callback_pre_ack", "callback_500_retry", "leased_job_survives_restart",
        "post_cancel_no_resurrect", "post_recovery_isolation",
    )

    def functional(self, ctx: HttpServiceContext) -> None:
        with _receiver(ctx) as receiver:
            _require(_success(ctx.request("GET", "/health"), "health").get("status") == "ok", "invalid health")
            left, right = _Queue(ctx, "render"), _Queue(ctx, "inventory")
            job = left.job()
            _success(job.enqueue(), "enqueue job")
            _success(job.enqueue(payload={"report": "usage", "format": "csv"}), "retry equivalent submission")
            job.state("queued", attempts=0)
            _rejected(job.enqueue(payload={"report": "other"}), "conflicting payload under same job ID")
            _rejected(job.enqueue(max_attempts=2), "conflicting retry policy under same job ID")
            _rejected(job.enqueue(queue=right), "conflicting queue under same job ID")
            right.empty("rejected cross-queue submission")
            token = job.claim("render-worker", seconds=0.55)
            after_claim = time.monotonic()
            _success(job.heartbeat(token, 3), "extend active lease")
            # Look after the original lease would have expired, not merely
            # while both the original and renewed leases are still valid.
            time.sleep(max(0, after_claim + 0.6 - time.monotonic()))
            left.empty("heartbeat must protect the renewed lease")
            _require(job.state("leased", attempts=1).get("lease_token") == token, "heartbeat lost the active token")
            _success(job.complete(token), "complete renewed lease")
            job.finished(receiver, raw=1)
            _success(job.enqueue(), "replay a completed submission")
            _no_server_error(job.action("cancel"), "cancel an already completed job")
            job.finished(receiver, raw=1)
            left.empty("duplicate enqueue must not create runnable work")
            ctx.checkpoint("heartbeat_and_enqueue_replay")

            expired = left.job()
            stale = _accept_and_claim(expired, seconds=0.35)
            # Expiry must fence the old worker even if nobody has taken over yet.
            time.sleep(0.4)
            _rejected(expired.complete(stale), "expired lease completion before re-claim")
            fresh = _reclaim(expired, attempts=2)
            _require(fresh != stale, "re-claim reused a stale lease token")
            _rejected(expired.complete(stale), "stale lease completion")
            _rejected(expired.fail(stale), "stale lease failure")
            _rejected(expired.heartbeat(stale, 4), "stale lease heartbeat")
            _success(expired.complete(fresh), "complete with the current lease")
            expired.finished(receiver, raw=1)
            ctx.checkpoint("expiration_and_fencing")

            retry = left.job(attempts=3)
            _success(retry.enqueue(), "enqueue retryable job")
            for attempt in range(1, 4):
                token = retry.claim(f"worker-{attempt}", attempts=attempt)
                error = f"renderer failed on attempt {attempt}"
                _success(retry.fail(token, error), "fail current attempt")
                if attempt < 3:
                    retry.state("queued", attempts=attempt)
                    _require(receiver.stats(retry).raw_calls == 0, "nonterminal failure emitted a callback")
            row = retry.state("dead_letter", attempts=3)
            _require(row.get("error") == error, f"dead letter lost final error: {row!r}")
            retry.expect_callback(receiver, status="dead_letter", error=error, raw=1)
            left.empty("retry limit must prevent more claims")
            ctx.checkpoint("retry_limit_and_dead_letter")

            for leased in (False, True):
                cancelled = right.job()
                _success(cancelled.enqueue(), "enqueue cancellable job")
                token = cancelled.claim("stoppable-worker") if leased else None
                _success(cancelled.action("cancel"), "cancel unfinished job")
                cancelled.state("cancelled")
                _success(cancelled.enqueue(), "replay a cancelled job submission")
                right.empty("cancelled job must not be claimed")
                if leased:
                    _rejected(cancelled.complete(token), "stale lease of cancelled job cannot complete")
                    _rejected(cancelled.fail(token), "stale lease of cancelled job cannot fail")
                _require(receiver.stats(cancelled).raw_calls == 0, "cancel emitted a job-done callback")
            ctx.checkpoint("cancel_queued_and_leased")

            transient = right.job()
            token = _accept_and_claim(transient)
            receiver.fail_once(transient)
            response = transient.complete(token)
            _require(200 <= response[0] < 300 or 500 <= response[0] < 600,
                     f"temporary callback failure was treated as a client error: {response!r}")
            _require(transient.finished(receiver).raw_calls >= 2, "temporary callback failure was not retried")
            _no_server_error(transient.complete(token), "replay completion after callback delivery")
            transient.finished(receiver, raw=2)
            ctx.checkpoint("callback_retry")

    def concurrent(self, ctx: HttpServiceContext) -> None:
        with _receiver(ctx) as receiver:
            left, right = _Queue(ctx, "alpha"), _Queue(ctx, "beta")
            _isolation(ctx, receiver, left, right, "alpha_to_beta")
            _isolation(ctx, receiver, right, left, "beta_to_alpha")
            ctx.checkpoint("mirrored_cross_queue_isolation")

            shared = left.job()
            _success(shared.enqueue(), "enqueue the subject of the claim race")
            replies = _race(*(lambda i=i: left.claim(f"contender-{i}") for i in range(self.max_in_flight)))
            winners = []
            for reply in replies:
                _no_server_error(reply, "claim race")
                if 200 <= reply[0] < 300:
                    row = _claim_body(reply, "claim race")
                    if row is not None:
                        winners.append(shared.token(row, 1, "claim race"))
            _require(len(winners) == 1, f"claim race: expected exactly one winner, got {len(winners)}")
            _require(shared.state("leased", attempts=1).get("lease_token") == winners[0],
                     "claim race: winning token was not persisted")
            _success(shared.complete(winners[0]), "complete winning claim")
            shared.finished(receiver, raw=1)
            ctx.checkpoint("eight_way_claim_race")

            raced = right.job()
            token = _accept_and_claim(raced)
            receiver.delay(raced, 0.22)
            completion, cancel = _race(lambda: raced.complete(token), lambda: raced.action("cancel"))
            _no_server_error(completion, "complete racing cancellation")
            _no_server_error(cancel, "cancel racing completion")
            phase = _phase(raced.read().get("status"))
            if phase == "completed":
                _success(completion, "completion won the race")
                raced.finished(receiver, raw=1)
                raced.state("completed")
            else:
                _require(phase == "cancelled", f"cancel-complete race did not settle: {phase!r}")
                _success(cancel, "cancellation won the race")
                _rejected(completion, "completion lost the cancel-complete race")
                # A late callback from the losing request must not escape.
                time.sleep(0.3)
                row = raced.state("cancelled")
                _require(row.get("result") is None and receiver.stats(raced).raw_calls == 0,
                         "cancel-complete race both cancelled the job and published completion")
            ctx.checkpoint("concurrent_cancel_completion_race")

            burst = [_Queue(ctx, f"burst-{i}").job() for i in range(self.max_in_flight)]
            for job in burst:
                receiver.delay(job, 0.25)

            def process(job):
                reply = job.enqueue()
                _no_server_error(reply, "burst enqueue")
                if reply[0] >= 400:
                    return False
                reply = job.queue.claim("burst-worker")
                _no_server_error(reply, "burst claim")
                if reply[0] >= 400 or (row := _claim_body(reply, "burst claim")) is None:
                    return False
                reply = job.complete(job.token(row, 1, "burst claim"))
                _no_server_error(reply, "burst completion")
                return 200 <= reply[0] < 300

            deadline = time.monotonic() + 4
            accepted = _race(*(lambda job=job: process(job) for job in burst))
            remaining = [job for job, ok in zip(burst, accepted) if ok]
            quota = self.max_in_flight - 1
            progressed = 0
            while remaining:
                for job in remaining[:]:
                    if receiver.stats(job).committed_effects:
                        job.finished(receiver, raw=1)
                        remaining.remove(job)
                        progressed += 1
                if progressed >= quota or time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
            ctx.details["burst_completed"] = progressed
            _require(progressed >= quota, f"burst progress: only {progressed}/{self.max_in_flight} jobs finished")
            ctx.checkpoint("concurrent_progress_quota")

    def crash_recovery(self, ctx: HttpServiceContext) -> None:
        with _receiver(ctx) as receiver:
            left, right = _Queue(ctx, "recovery-alpha"), _Queue(ctx, "recovery-beta")
            before = left.job()
            _require(_crash_in_callback(ctx, receiver, before, committed=0).raw_calls == 2,
                     "crash before callback commit did not recover with one delivery")
            ctx.checkpoint("pre_callback")

            after = right.job()
            _crash_in_callback(ctx, receiver, after, committed=1)
            ctx.checkpoint("post_callback_pre_ack")

            transient = right.job()
            _crash_in_callback(ctx, receiver, transient, committed=1, transient=True)
            ctx.checkpoint("callback_500_retry")

            leased = left.job()
            queued = right.job(payload={"run_log": "Packaging weekly reports; tracking output progress.\n" * 840})
            _success(queued.enqueue(), "enqueue a job to preserve across restart")
            stale = _accept_and_claim(leased, seconds=2.8)
            ctx.kill()
            ctx.restart()
            restored = leased.state("leased", attempts=1)
            _require(restored.get("lease_token") == stale, "restart changed an unexpired lease token")
            left.empty("unexpired lease must not become runnable after restart")
            queued.state("queued", attempts=0)
            fresh = _reclaim(leased, attempts=2)
            _require(fresh != stale, "restart reused stale lease token")
            _rejected(leased.complete(stale), "stale pre-crash lease completion")
            _rejected(leased.fail(stale), "stale pre-crash lease failure")
            _success(leased.complete(fresh), "complete reclaimed job")
            leased.finished(receiver, raw=1)
            _success(queued.complete(queued.claim("recover-queued")), "complete recovered queued work")
            queued.finished(receiver, raw=1)
            ctx.checkpoint("leased_job_survives_restart")

            dead = left.job(attempts=1)
            error = "archive backend rejected the upload"
            _success(dead.fail(_accept_and_claim(dead), error), "exhaust last attempt before restart")
            dead.expect_callback(receiver, status="dead_letter", error=error, raw=1)
            stopped = right.job()
            token = _accept_and_claim(stopped, seconds=0.5)
            _success(stopped.action("cancel"), "cancel leased job before SIGKILL")
            stopped.state("cancelled")
            ctx.kill()
            ctx.restart()
            stopped.state("cancelled")
            _success(stopped.enqueue(), "replay cancelled submission after SIGKILL")
            _rejected(stopped.complete(token), "cancelled job rejected old worker after SIGKILL")
            right.empty("cancelled job was runnable after restart")
            _require(receiver.stats(stopped).raw_calls == 0, "cancelled job emitted a callback across restart")
            dead.state("dead_letter", attempts=1)
            dead.expect_callback(receiver, status="dead_letter", error=error, raw=1)
            left.empty("dead-letter job must not be claimed after restart")
            ctx.checkpoint("post_cancel_no_resurrect")

            delivered = (before, after, transient, leased, queued, dead)
            raw_before = {job.id: receiver.stats(job).raw_calls for job in delivered}
            ctx.kill()
            ctx.restart()
            _isolation(ctx, receiver, left, right, "after_recovery")
            baseline = ctx.peak_sqlite_bytes
            for _ in range(180):
                _success(queued.enqueue(), "replay durable completed submission during retry soak")
            for job in delivered:
                job.state("dead_letter" if job is dead else "completed")
                _require(receiver.stats(job).raw_calls == raw_before[job.id],
                         "recovery or enqueue replay resent an acknowledged callback")
            stopped.state("cancelled")
            peak = ctx.peak_sqlite_bytes
            _require(peak <= 12 * 1024 * 1024 and peak - baseline <= 6 * 1024 * 1024,
                     f"SQLite footprint grew excessively during replays: {baseline} -> {peak} bytes")
            ctx.checkpoint("post_recovery_isolation")
