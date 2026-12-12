"""Black-box checks for resumable artifact ingress and atomic object publication.

The offset model comes from https://tus.io/protocols/resumable-upload. The
lost-response/duplicate-publication case is motivated by tusd issue #1364
(https://github.com/tus/tusd/issues/1364, 2026-04-09). This task is not a tus
conformance suite: it separates staging bytes from publishing a verified object.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.parse import quote, unquote, urlsplit

from slb.http_services import register_http_service
from slb.http_services._common import _JsonReplyHandler, _Listener, _require, _restart_with_listener
from slb.v2.track_c_http import CandidateHTTPError, HttpServiceContext


class _ObjectGateway(_Listener):
    """Translate object PUTs to the shared gateway's atomic ledger and faults.

    The published resource identity comes from the request path. The ledger
    binds it to the size and digest of the actual binary body, not just the
    client's checksum claim. Invalid PUTs count as attempts, too.
    """

    def __init__(self, proxy):
        self.proxy = proxy
        self.lock = threading.Lock()
        self.attempts = Counter()
        self._drop_committed_reply = {}

    def stats(self, upload_id):
        return self.proxy.stats("charge", upload_id)

    @property
    def raw_calls(self):
        with self.lock:
            return sum(self.attempts.values())

    def calls_for(self, upload_id):
        with self.lock:
            return self.attempts[upload_id]

    def delay(self, upload_id, seconds):
        return self.proxy.delay("charge", upload_id, seconds)

    def unavailable(self, upload_id, count=1):
        self.proxy.fail("charge", upload_id, count=count)

    def lose_committed_reply(self, upload_id, *, subsequent_failures=0):
        with self.lock:
            self._drop_committed_reply[upload_id] = subsequent_failures

    def kill_at(self, upload_id, phase, pid):
        self.proxy.kill_at("charge", upload_id, phase, pid)

    def __enter__(self):
        gateway = self
        port = urlsplit(self.proxy.url).port

        class Handler(_JsonReplyHandler):
            def do_PUT(self):
                self.close_connection = True
                route = self.path.split("/")
                upload_id = unquote(route[-1]) if len(route) == 3 and route[:2] == ["", "objects"] else ""
                with gateway.lock:
                    gateway.attempts[upload_id] += 1
                try:
                    if not upload_id:
                        self.reply(404, {"error": "expected an object resource"})
                        return
                    try:
                        length = int(self.headers.get("Content-Length", ""))
                        if not 0 <= length <= 8 * 1024 * 1024:
                            raise ValueError
                        body = self.rfile.read(length)
                        checksum = hashlib.sha256(body).hexdigest()
                        if len(body) != length or checksum != self.headers.get("X-Artifact-SHA256"):
                            raise ValueError
                    except ValueError:
                        self.reply(400, {"error": "invalid object bytes or checksum"})
                        return
                    claim = {"idempotency_key": upload_id, "size": length, "sha256": checksum}
                    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
                        conn.request("POST", "/charge", json.dumps(claim), {"Content-Type": "application/json"})
                        response = conn.getresponse()
                        status, receipt = response.status, json.loads(response.read())
                    if not 200 <= status < 300:
                        self.reply(503 if status == 500 else status, receipt)
                        return
                    with gateway.lock:
                        failures = gateway._drop_committed_reply.pop(upload_id, None)
                        if failures:
                            gateway.unavailable(upload_id, count=failures)
                    if failures is None:
                        self.reply(status, {"object_id": receipt["charge_id"]})
                except (OSError, http.client.HTTPException):
                    pass  # The proxy can cut off a reply at a SIGKILL hook.

        return self._start_listener(Handler)


def _object_gateway(ctx):
    return _restart_with_listener(ctx, _ObjectGateway)


def _ok(status):
    return 200 <= status < 300


def _rejected(status):
    return 400 <= status < 500


def _success(status, action):
    _require(_ok(status), f"{action}: expected success, got HTTP {status}")


def _reject(status, action):
    _require(_rejected(status), f"{action}: expected client rejection, got HTTP {status}")


def _action(ctx, method, path, body=None, *, inspect_reply=False):
    # The outcome is observable on GET; a successful mutation can have no body.
    with closing(ctx.http_connection()) as conn:
        try:
            headers = {"Content-Type": "application/json"} if body is not None else {}
            conn.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = conn.getresponse()
            if not inspect_reply:
                return response.status
            raw = response.read(1024 * 1024 + 1)
            _require(len(raw) <= 1024 * 1024, f"{method} {path}: response body too large")
            try:
                reply = json.loads(raw) if raw else {}
            except (ValueError, RecursionError) as exc:
                raise CandidateHTTPError(f"{method} {path}: invalid JSON response") from exc
            _require(isinstance(reply, dict), f"{method} {path}: expected a JSON object")
            return response.status, reply
        except (OSError, http.client.HTTPException) as exc:
            ctx._remaining()
            raise CandidateHTTPError(f"{method} {path}: {type(exc).__name__}: {exc}") from exc


def _until(ctx, probe, message, deadline=None):
    limit = time.monotonic() + 3 if deadline is None else deadline
    while True:
        result = probe()
        if result:
            return result
        _require(time.monotonic() < limit, message)
        time.sleep(min(0.02, ctx._remaining()))


def _digest(content):
    return hashlib.sha256(content).hexdigest()


class _Upload:
    def __init__(self, ctx, content, *, advertised_hash=None):
        self.ctx, self.content = ctx, content
        self.meta = {"size": len(content), "sha256": advertised_hash or _digest(content)}
        code, row = ctx.request("POST", "/uploads", self.meta)
        _success(code, "create upload")
        self.id = row.get("upload_id")
        _require(isinstance(self.id, str) and bool(self.id.strip()), "new upload has no identifier")
        self.path = f"/uploads/{quote(self.id, safe='')}"
        self.progress(0, "open")

    def append(self, offset, chunk):
        return self.send_chunk(offset=offset, chunk=base64.b64encode(chunk).decode("ascii"))

    def send_chunk(self, **body):
        return _action(self.ctx, "PATCH", self.path, body)

    def finalize(self):
        return _action(self.ctx, "POST", self.path + "/finalize", {})

    def abort(self, *, inspect_reply=False):
        return _action(self.ctx, "DELETE", self.path, inspect_reply=inspect_reply)

    def read(self):
        status, row = self.ctx.request("GET", self.path)
        _success(status, "read upload (including after restart)")
        _require(row.get("upload_id") == self.id and row.get("size") == self.meta["size"]
                 and str(row.get("sha256")).lower() == self.meta["sha256"].lower(),
                 f"upload identity or metadata changed: {row!r}")
        offset = row.get("offset")
        _require(type(offset) is int and 0 <= offset <= len(self.content), f"invalid upload offset: {offset!r}")
        _require(isinstance(row.get("status"), str) and bool(row["status"]), f"invalid upload state: {row!r}")
        _require(row["status"] == "published" or not row.get("object_id"),
                 f"unpublished upload exposed a confirmed receipt: {row!r}")
        return row

    def progress(self, offset, *states):
        row = self.read()
        _require(row["offset"] == offset, f"durable offset should be {offset}, got {row['offset']}")
        _require(not states or row["status"] in states, f"expected upload state {states}, got {row['status']}")
        return row

    def stage(self, split=None):
        if split is None:
            chunks = (self.content,) if self.content else ()
        else:
            chunks = self.content[:split], self.content[split:]
        offset = 0
        for chunk in chunks:
            _success(self.append(offset, chunk), "stage sequential chunk")
            offset += len(chunk)
        self.progress(len(self.content), "open")
        return self

    def published(self, gateway, *, once=False, deadline=None):
        def confirmed():
            row = self.read()
            return row if row["status"] == "published" else None

        row = _until(self.ctx, confirmed, "upload did not reach published state", deadline)
        stats = gateway.stats(self.id)
        _require(stats.committed_effects == 1, "published without a committed object at the gateway")
        _require(stats.payload["size"] == len(self.content) and stats.payload["sha256"] == _digest(self.content),
                 "the published object has incorrect bytes or checksum")
        _require(row.get("object_id") == stats.response["charge_id"] and row["offset"] == len(self.content),
                 "published snapshot has the wrong receipt or offset")
        if once:
            _require(gateway.calls_for(self.id) == 1, "one successful publish should use one gateway call")
        return row["object_id"]

    def publish(self, gateway, *, once=True, deadline=None):
        _success(self.finalize(), "finalize complete upload")
        return self.published(gateway, once=once, deadline=deadline)

    def replay(self, gateway, receipt):
        calls = gateway.raw_calls
        status, reply = self.ctx.request("POST", self.path + "/finalize", {})
        _success(status, "replay confirmed finalize")
        _require(reply.get("object_id") == receipt and self.published(gateway) == receipt,
                 "finalize replay did not return the confirmed receipt")
        _require(gateway.raw_calls == calls, "finalize replay called the gateway after confirmation")


def _never_published(upload, gateway, message):
    _require(gateway.calls_for(upload.id) == 0 and upload.read()["status"] != "published", message)


def _recover(upload, gateway):
    def attempt():
        if upload.read()["status"] == "published":
            return True  # Also accept recovery on startup or via background work.
        code = upload.finalize()
        _require(_ok(code) or 500 <= code < 600, f"publish retry was not usable: HTTP {code}")
        return upload.read()["status"] == "published"

    _until(upload.ctx, attempt, "publish did not recover after the gateway became available")
    return upload.published(gateway)


def _abandoned(upload, gateway, offset, *, prior_calls=0):
    upload.progress(offset, "aborted")
    _success(upload.abort(), "replay abandonment")
    _reject(upload.append(offset, b"late"), "chunk after abort")
    _reject(upload.finalize(), "finalize after abort")
    upload.progress(offset, "aborted")
    _require(gateway.calls_for(upload.id) == prior_calls and not gateway.stats(upload.id).committed_effects,
             "aborted upload published or made a new gateway call")


def _race(*actions):
    barrier = threading.Barrier(len(actions))

    def run(action):
        barrier.wait(timeout=2)
        return action()

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        return list(pool.map(run, actions))


def _isolation(ctx, gateway, slow, fast, label):
    slow.stage(17117)
    split = 9231
    _success(fast.append(0, fast.content[:split]), "stage sibling prefix")
    window = gateway.delay(slow.id, 1.1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(slow.finalize)
        _require(window.entered.wait(5), "slow upload did not reach the object gateway")
        try:
            started = time.monotonic()
            fast.progress(split, "open")
            read_at = time.monotonic()
            _success(fast.append(split, fast.content[split:]), "unrelated chunk write")
            written_at = time.monotonic()
            fast.publish(gateway, deadline=window.delay_start_ts + 1.1)
            published_at = time.monotonic()
        except (AssertionError, CandidateHTTPError) as exc:
            raise AssertionError(f"cross-upload isolation failed ({label}): {exc}") from exc
        _success(pending.result(), "slow upload finalize")
        _require(window.finished.wait(5), "slow object publish did not finish")
    _require(window.delay_start_ts <= started <= read_at <= written_at <= published_at < window.delay_end_ts,
             f"cross-upload isolation failed ({label}): unrelated read, chunk and publish did not finish during delay")
    slow.published(gateway, once=True)
    ctx.details.setdefault("isolation", {})[label] = {
        "read_seconds": round(read_at - started, 4),
        "read_and_write_seconds": round(written_at - started, 4),
        "read_write_and_publish_seconds": round(published_at - started, 4),
        "delay_seconds": round(window.delay_end_ts - window.delay_start_ts, 4),
    }


def _kill_during_put(ctx, gateway, upload, phase, *, committed):
    gateway.kill_at(upload.id, phase, ctx.pid)
    try:
        upload.finalize()
    except CandidateHTTPError:
        pass  # A synchronous finalize loses its public response to the kill.
    ctx.wait_killed()
    stats = gateway.stats(upload.id)
    _require(stats.raw_calls == 1 and stats.committed_effects == committed,
             f"did not reach object publication kill boundary: {phase}")


def _outage(upload, gateway):
    gateway.unavailable(upload.id)
    code = upload.finalize()
    _require(_ok(code) or 500 <= code < 600, f"transient publish failure is not retryable: HTTP {code}")
    _until(upload.ctx, lambda: gateway.stats(upload.id).raw_calls, "transient publish fault was not reached")


@register_http_service("resumable_upload_registry_service")
class ResumableUploadRegistryService:
    max_in_flight = 8
    crash_scenarios = (
        "partial_upload", "aborted_tombstone", "before_object_commit", "after_object_commit_before_reply",
        "ambiguous_publish_restart", "confirmed_publish_restart",
    )

    def functional(self, ctx: HttpServiceContext) -> None:
        with _object_gateway(ctx) as gateway:
            head, tail = b"\x00\xffSDK\x80", b"\x01\x00tail\r\n"
            upload = _Upload(ctx, head + tail, advertised_hash=_digest(head + tail).upper())
            _reject(upload.append(1, head), "out-of-order chunk gap")
            upload.progress(0, "open")
            _success(upload.append(0, head), "append initial chunk")
            _success(upload.append(0, head), "retry exact initial chunk")
            upload.progress(len(head), "open")
            _reject(upload.append(0, bytes(reversed(head))), "conflicting chunk replay")
            _reject(upload.append(0, head[:-1]), "retry at the wrong chunk boundary (prefix)")
            _reject(upload.append(1, head[1:]), "overlapping chunk")
            _reject(upload.append(len(head), tail + b"X"), "chunk beyond expected size")
            for body in ({"offset": -1, "chunk": "AA=="}, {"offset": True, "chunk": "AA=="},
                         {"offset": len(head), "chunk": "not base64!"}):
                _reject(upload.send_chunk(**body), "malformed chunk metadata")
            upload.progress(len(head), "open")
            _success(upload.append(len(head), tail), "append final chunk after rejections")
            _success(upload.append(0, head), "retry earlier chunk after later progress")
            upload.progress(len(head + tail), "open")
            receipt = upload.publish(gateway)
            upload.replay(gateway, receipt)
            _reject(upload.append(0, head), "chunk after publication")
            ctx.checkpoint("offset_integrity")

            wrong = _Upload(ctx, head, advertised_hash=_digest(bytes(reversed(head)))).stage()
            calls = gateway.raw_calls
            _reject(wrong.finalize(), "checksum mismatch at full length")
            _never_published(wrong, gateway, "checksum mismatch reached the object gateway")
            _require(gateway.raw_calls == calls, "checksum mismatch attempted publication under another identity")
            partial = _Upload(ctx, head + tail)
            _success(partial.append(0, head), "stage partial upload")
            _reject(partial.finalize(), "incomplete upload")
            partial.progress(len(head), "open")
            _require(gateway.raw_calls == calls, "incomplete object reached the gateway")
            _success(partial.append(len(head), tail), "continue after early finalize")
            partial.publish(gateway)
            _Upload(ctx, b"").publish(gateway)
            ctx.checkpoint("checksum_and_completion")

            abandoned = _Upload(ctx, head + b"more")
            _success(abandoned.append(0, head), "stage bytes before abandonment")
            _success(abandoned.abort(), "abandon partial upload")
            _abandoned(abandoned, gateway, len(head))
            code = upload.abort()
            _require(_rejected(code) or _ok(code), "abandoning a published upload failed uncleanly")
            _require(upload.published(gateway, once=True) == receipt, "abandon changed a published receipt")
            for bad_meta in ({"size": -1, "sha256": _digest(b"")}, {"size": 1, "sha256": "xyz"}):
                _reject(_action(ctx, "POST", "/uploads", bad_meta), "invalid upload declaration")
            ctx.checkpoint("abort_and_replay")

            retry = _Upload(ctx, b"temporary outage, then recovery").stage(11)
            _outage(retry, gateway)
            retry.replay(gateway, _recover(retry, gateway))
            _require(gateway.calls_for(retry.id) >= 2, "503 was not followed by a publish retry")

            cancel_retry = _Upload(ctx, b"withdraw after a declined publish").stage()
            _outage(cancel_retry, gateway)
            _require(not gateway.stats(cancel_retry.id).committed_effects, "503 unexpectedly committed an object")
            _success(cancel_retry.abort(), "abandon after definitive publish failure")
            _abandoned(cancel_retry, gateway, len(cancel_retry.content), prior_calls=1)

            ambiguous = _Upload(ctx, b"object committed without a receipt").stage(12)
            gateway.lose_committed_reply(ambiguous.id, subsequent_failures=1)
            ambiguous.finalize()
            _until(ctx, lambda: gateway.stats(ambiguous.id).committed_effects, "lost reply did not follow a commit")
            ambiguous.finalize()  # The next attempt is refused; the first commit is still real.
            ambiguous.abort()  # No abandonment can be affirmed over that commit.
            _require(ambiguous.read()["status"] != "aborted", "abort hid a committed ambiguous publish after 503")
            ambiguous.replay(gateway, _recover(ambiguous, gateway))
            ctx.checkpoint("gateway_retry_and_ambiguity")

    def concurrent(self, ctx: HttpServiceContext) -> None:
        with _object_gateway(ctx) as gateway:
            for mirror in (False, True):
                left = _Upload(ctx, bytes(range(256)) * 128 + b"left")
                right = _Upload(ctx, bytes(reversed(range(256))) * 128 + b"right")
                if mirror:
                    _isolation(ctx, gateway, right, left, "right_slow_left_fast")
                else:
                    _isolation(ctx, gateway, left, right, "left_slow_right_fast")
            ctx.checkpoint("mirrored_publish_isolation")

            head, wrong, tail = b"correct prefix", b"another prefix", b"\x00finish\xff"
            upload = _Upload(ctx, head + tail)
            correct = lambda: upload.append(0, head)
            different = lambda: upload.append(0, wrong)
            good, bad = _race(correct, different)
            _require((_ok(good) and _rejected(bad)) or (_ok(bad) and _rejected(good)),
                     f"conflicting chunks at the same offset had no single winner: {good}, {bad}")
            winner, loser = (correct, different) if _ok(good) else (different, correct)
            upload.progress(len(head), "open")
            _success(winner(), "replay the winning chunk")
            _reject(loser(), "replay the losing chunk")
            _success(upload.append(len(head), tail), "append after chunk race")
            if _ok(good):
                upload.publish(gateway)
            else:
                _reject(upload.finalize(), "checksum mismatch after conflicting chunk race")
                _never_published(upload, gateway, "wrong winner was published after chunk race")
            ctx.checkpoint("conflicting_chunk_race")

            shared = _Upload(ctx, b"finalize this only once\x00\xff").stage(9)
            window = gateway.delay(shared.id, 0.25)
            statuses = _race(*([shared.finalize] * self.max_in_flight))
            _require(window.finished.wait(5), "delayed publish for finalize race never finished")
            _require(all(_ok(code) or _rejected(code) for code in statuses) and any(map(_ok, statuses)),
                     f"concurrent finalize calls were not usable: {statuses}")
            shared.replay(gateway, shared.published(gateway, once=True))
            ctx.checkpoint("concurrent_finalize_replay")

            # Cover both possible orderings: an abort before any call can win,
            # and an abort during a committing PUT must not become terminal.
            for during_put in (False, True):
                contested = _Upload(ctx, b"artifact with a contested fate").stage()
                if during_put:
                    window = gateway.delay(contested.id, 0.45)
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        pending = pool.submit(contested.finalize)
                        _require(window.entered.wait(5), "abort race never reached its in-flight publish")
                        abort_result = contested.abort(inspect_reply=True)
                        finalize_code = pending.result()
                    _require(window.finished.wait(5), "in-flight publish did not reach the commit boundary")
                else:
                    abort_result, finalize_code = _race(lambda: contested.abort(inspect_reply=True),
                                                        contested.finalize)
                abort_code, abort_reply = abort_result
                _require(all(_ok(code) or _rejected(code) for code in (abort_code, finalize_code)),
                         f"abort/finalize race failed uncleanly: {abort_code}, {finalize_code}")

                def terminal():
                    state = contested.read()["status"]
                    return state if state in {"aborted", "published"} else None

                outcome = _until(ctx, terminal, "abort/finalize race never settled")
                claimed = abort_reply.get("status")
                _require(claimed not in ("aborted", "published") or claimed == outcome,
                         f"abort/finalize race advertised {claimed} but settled as {outcome}")
                if outcome == "aborted":
                    _abandoned(contested, gateway, len(contested.content))
                else:
                    contested.replay(gateway, contested.published(gateway, once=True))
            ctx.checkpoint("abort_vs_finalize")

    def crash_recovery(self, ctx: HttpServiceContext) -> None:
        with _object_gateway(ctx) as gateway:
            chunks = (bytes(range(256)) * 256, b"another\x00chunk\xff", b"resumed\x80tail")
            partial = _Upload(ctx, b"".join(chunks))
            _success(partial.append(0, chunks[0]), "stage partial chunk before crash")
            second = len(chunks[0])
            _success(partial.append(second, chunks[1]), "acknowledge another partial chunk")
            durable = second + len(chunks[1])
            ctx.kill()
            ctx.restart()
            partial.progress(durable, "open")
            _success(partial.append(second, chunks[1]), "replay last durable chunk after crash")
            partial.progress(durable, "open")
            _success(partial.append(durable, chunks[2]), "resume from durable offset after crash")
            partial.publish(gateway)
            ctx.checkpoint("partial_upload")

            aborted = _Upload(ctx, b"abandoned staging bytes")
            _success(aborted.append(0, aborted.content[:9]), "stage bytes before abortion")
            _success(aborted.abort(), "acknowledge abandonment before crash")
            ctx.kill()
            ctx.restart()
            _abandoned(aborted, gateway, 9)
            ctx.checkpoint("aborted_tombstone")

            for name, phase, committed in (
                ("before_object_commit", "pre_downstream_kill9", 0),
                ("after_object_commit_before_reply", "post_downstream_pre_ack_kill9", 1),
            ):
                before = gateway.proxy.committed_effects
                upload = _Upload(ctx, b"publish crash boundary\x00" + name.encode()).stage(13)
                _kill_during_put(ctx, gateway, upload, phase, committed=committed)
                ctx.restart()
                upload.progress(len(upload.content))
                if committed:
                    upload.abort()
                    _require(upload.read()["status"] != "aborted", "abort hid a committed publish after SIGKILL")
                else:
                    _require(upload.read()["status"] != "aborted", "crash abandoned an active upload")
                upload.replay(gateway, _recover(upload, gateway))
                _require(gateway.proxy.committed_effects == before + 1,
                         "restart created an extra gateway object")
                ctx.checkpoint(name)

            ambiguous = _Upload(ctx, b"SIGKILL after lost reply observed by service").stage(5)
            gateway.lose_committed_reply(ambiguous.id, subsequent_failures=10**9)
            ambiguous.finalize()
            _until(ctx, lambda: gateway.stats(ambiguous.id).committed_effects, "no commit before lost reply")
            _require(ambiguous.read()["status"] != "published", "service confirmed a reply it never received")
            ctx.kill()
            gateway.unavailable(ambiguous.id)  # Allow reconciliation after one more transient failure.
            ctx.restart()
            ambiguous.progress(len(ambiguous.content))
            ambiguous.abort()
            _require(ambiguous.read()["status"] != "aborted", "restart did not retain an ambiguous publish")
            ambiguous.replay(gateway, _recover(ambiguous, gateway))
            ctx.checkpoint("ambiguous_publish_restart")

            confirmed = _Upload(ctx, b"confirmed receipt before abrupt stop\xff").stage(9)
            receipt = confirmed.publish(gateway)
            calls = gateway.raw_calls
            ctx.kill()
            ctx.restart()
            _require(confirmed.published(gateway, once=True) == receipt, "restart lost a confirmed receipt")
            confirmed.replay(gateway, receipt)
            _require(gateway.raw_calls == calls, "restart re-published a confirmed object")
            ctx.checkpoint("confirmed_publish_restart")
