"""Black-box profiles for a Flyway-style migration runner.

Flyway's schema history records checksums and success, and validation flags
changed applied scripts (see Redgate's Flyway schema history documentation,
linked in the candidate queue). This task adds the remote receipt boundary:
a durable local ledger must distinguish an effect from its acknowledgment.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from urllib.parse import quote
from uuid import uuid4

from slb.http_services import register_http_service
from slb.http_services._common import _GatewayServer, _WireReplyHandler, _require, _server_thread
from slb.v2.track_c_http import CandidateHTTPError, HttpServiceContext


_FIELDS = ("database", "version", "checksum", "script")
_BEFORE_EFFECT = "pre_downstream_kill9"
_AFTER_EFFECT = "post_downstream_pre_ack_kill9"


def _wire(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _identity(body):
    return hashlib.sha256(_wire(body)).hexdigest()


class _Gateway:
    """Domain HTTP adapter over the shared proxy's commit ledger and kill hooks.

    A changed script is a distinct operation, so proxy deduplication can't hide
    an illegal execution after checksum drift. Replaying exactly the same bytes
    of SQL for the same version, checksum and target returns the same receipt.
    """

    def __init__(self, proxy):
        self.proxy = proxy
        self.lock = threading.Lock()
        self.permanent = set()
        self.drop_after_commit = set()
        self._requests = 0
        self._observed = Counter()

    @property
    def raw_calls(self):
        with self.lock:
            return self._requests

    def observed(self, migration, status):
        with self.lock:
            return self._observed[migration.key, status]

    def stats(self, migration):
        return self.proxy.stats("charge", migration.key)

    def delay(self, migration, seconds):
        return self.proxy.delay("charge", migration.key, seconds)

    def outage(self, migration, count=10**9):
        self._outage(migration.key, count)

    def _outage(self, key, count=10**9):
        self.proxy.fail("charge", key, count=count)

    def reject(self, migration):
        with self.lock:
            self.permanent.add(migration.key)
            self.outage(migration)

    def lose_reply(self, migration):
        with self.lock:
            self.drop_after_commit.add(migration.key)

    def kill_at(self, migration, phase, pid):
        self.proxy.kill_at("charge", migration.key, phase, pid)

    @contextmanager
    def serve(self):
        fixture = self
        upstream_port = int(self.proxy.url.rsplit(":", 1)[1])

        class Handler(_WireReplyHandler):
            def reply(self, status, payload):
                super().reply(status, _wire(payload))

            def do_POST(self):
                self.close_connection = True
                with fixture.lock:
                    fixture._requests += 1
                try:
                    if self.path != "/ddl/apply":
                        self.reply(404, {"error": "unknown gateway route"})
                        return
                    try:
                        size = int(self.headers.get("Content-Length", "0"))
                        if not 0 < size <= 65_536:
                            raise ValueError
                        data = json.loads(self.rfile.read(size))
                        body = {field: data[field] for field in _FIELDS}
                        if (type(body["version"]) is not int or body["version"] <= 0
                                or any(not isinstance(body[k], str) or not body[k].strip()
                                       for k in ("database", "checksum", "script"))):
                            raise ValueError
                        key = _identity(body)
                    except (ValueError, TypeError, KeyError, RecursionError):
                        self.reply(400, {"error": "invalid migration payload"})
                        return

                    conn = http.client.HTTPConnection("127.0.0.1", upstream_port, timeout=5)
                    try:
                        conn.request("POST", "/charge", _wire(body | {"idempotency_key": key}),
                                     {"Content-Type": "application/json"})
                        response = conn.getresponse()
                        status, result = response.status, json.loads(response.read())
                    finally:
                        conn.close()
                    if status == 200:
                        with fixture.lock:
                            if key in fixture.drop_after_commit:
                                fixture.drop_after_commit.remove(key)
                                # Keep the uncertainty observable even for a runner
                                # that automatically retries after losing the reply.
                                fixture._outage(key)
                                fixture._observed[key, "lost_reply"] += 1
                                return
                        result = {"receipt": result["charge_id"]}
                    elif status == 500:
                        with fixture.lock:
                            if key in fixture.permanent:
                                status, result = 422, {"error": "DDL rejected: invalid schema change"}
                    self.reply(status, result)
                    with fixture.lock:
                        fixture._observed[key, status] += 1
                except (OSError, http.client.HTTPException):
                    # Preserve the proxy's connection drop on a kill boundary.
                    pass

        with _GatewayServer(("127.0.0.1", 0), Handler) as server:
            self.url = f"http://127.0.0.1:{server.server_port}"
            thread = _server_thread(server)
            thread.start()
            try:
                yield self
            finally:
                server.shutdown()
                thread.join()

@contextmanager
def _gateway(ctx):
    proxy = ctx.proxy
    with _Gateway(proxy).serve() as gateway:
        ctx.proxy = gateway
        try:
            ctx.restart()
            yield gateway
        finally:
            ctx.proxy = proxy


def _ok(status, action):
    _require(200 <= status < 300, f"{action}: expected success, got HTTP {status}")


def _reject(status, action):
    _require(400 <= status < 500, f"{action}: expected client rejection, got HTTP {status}")


def _post(ctx, path, body):
    # POST may acknowledge without JSON. Check truth via the history route.
    conn = ctx.http_connection()
    try:
        conn.request("POST", path, _wire(body), {"Content-Type": "application/json"})
        return conn.getresponse().status
    except (OSError, http.client.HTTPException) as exc:
        ctx._remaining()
        raise CandidateHTTPError(f"POST {path}: {type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()


def _state(row):
    name = row["status"].strip().lower().replace("-", "_").replace(" ", "_")
    if name in {"completed", "complete", "done", "success", "succeeded"}:
        return "applied"
    if name in {"failure", "error", "rejected", "permanent_failure"}:
        return "failed"
    return name


def _until(ctx, probe, message, *, deadline=None):
    limit = time.monotonic() + 3 if deadline is None else deadline
    while True:
        if probe():
            return
        _require(time.monotonic() < limit, message)
        time.sleep(min(0.02, ctx._remaining()))


@dataclass(frozen=True)
class _Target:
    ctx: HttpServiceContext
    name: str

    @classmethod
    def new(cls, ctx, label):
        return cls(ctx, f"{label}-{uuid4().hex[:10]}")

    @property
    def path(self):
        return f"/databases/{quote(self.name, safe='')}/migrations"

    def history(self):
        status, body = self.ctx.request("GET", self.path)
        _ok(status, f"read history for {self.name}")
        rows = body.get("migrations")
        _require(body.get("database") == self.name and isinstance(rows, list),
                 f"not a migration history for {self.name}: {body!r}")
        _require(all(isinstance(row, dict) and type(row.get("version")) is int
                     and isinstance(row.get("checksum"), str) and row["checksum"].strip()
                     and isinstance(row.get("status"), str) and row["status"].strip() for row in rows),
                 f"invalid migration history for {self.name}: {rows!r}")
        versions = [row["version"] for row in rows]
        _require(versions == sorted(set(versions)), f"history is not uniquely ordered: {versions!r}")
        return {row["version"]: row for row in rows}

    def migration(self, version, script=None):
        script = script if script is not None else f"CREATE TABLE release_{version} (id INTEGER PRIMARY KEY);"
        checksum = hashlib.sha256(script.encode()).hexdigest()
        return _Migration(self, version, script, checksum)


@dataclass(frozen=True)
class _Migration:
    target: _Target
    version: int
    script: str
    checksum: str

    @property
    def body(self):
        return dict(version=self.version, checksum=self.checksum, script=self.script)

    @property
    def key(self):
        return _identity(self.body | {"database": self.target.name})

    def submit(self, **patch):
        return _post(self.target.ctx, self.target.path, self.body | patch)

    def row(self, history=None):
        if history is None:
            history = self.target.history()
        row = history.get(self.version)
        _require(row is not None, f"history lost registered version {self.version} on {self.target.name}")
        _require(row["checksum"] == self.checksum, f"history changed checksum for version {self.version}: {row!r}")
        return row

    def applied(self, gateway, *, calls=None, deadline=None):
        _until(self.target.ctx, lambda: _state(self.row()) == "applied",
               f"version {self.version} on {self.target.name} did not become applied", deadline=deadline)
        self.effects(gateway, 1, calls=calls)

    def effects(self, gateway, expected, *, calls=None):
        stats = gateway.stats(self)
        _require(stats.committed_effects == expected,
                 f"expected {expected} DDL effects for {self.target.name}@{self.version}, got {stats.committed_effects}")
        if calls is not None:
            _require(stats.raw_calls == calls,
                     f"expected {calls} gateway calls for {self.target.name}@{self.version}, got {stats.raw_calls}")


def _apply(migration, gateway):
    _ok(migration.submit(), f"apply version {migration.version} to {migration.target.name}")
    migration.applied(gateway, calls=1)


def _replay(migration, gateway):
    calls = gateway.raw_calls
    _ok(migration.submit(), "replay applied checksum")
    migration.applied(gateway)
    _require(gateway.raw_calls == calls, "applied migration replay contacted gateway")


def _no_dispatch(migration, gateway, action):
    calls = gateway.raw_calls
    _reject(migration.submit(), action)
    migration.effects(gateway, 0, calls=0)
    _require(gateway.raw_calls == calls, f"{action} reached the gateway")


def _recover(migration, gateway):
    def retry():
        status = migration.submit()
        _require(200 <= status < 300 or 400 <= status < 600,
                 f"unexpected response to retry: HTTP {status}")
        return _state(migration.row()) == "applied"

    _until(migration.target.ctx, retry, f"retry did not settle version {migration.version}")
    migration.effects(gateway, 1)
    _require(gateway.stats(migration).raw_calls >= 2, "recovery falsely claimed a gateway receipt")
    _replay(migration, gateway)


def _isolation(ctx, gateway, slow_target, other_target, existing, version, label):
    slow = slow_target.migration(version)
    fast = other_target.migration(version)
    seconds = 1.1
    window = gateway.delay(slow, seconds)
    with ThreadPoolExecutor(max_workers=1) as pool:
        in_flight = pool.submit(slow.submit)
        _require(window.entered.wait(5), "slow migration never reached the gateway")
        started = time.monotonic()
        try:
            _require(_state(existing.row()) == "applied", "unrelated history lost a settled migration")
            read_at = time.monotonic()
            _ok(fast.submit(), "apply migration on unrelated database")
            fast.applied(gateway, calls=1, deadline=window.delay_start_ts + seconds)
            completed = time.monotonic()
        except (AssertionError, CandidateHTTPError) as exc:
            raise AssertionError(f"cross-database isolation failed ({label}): {exc}") from exc
        _ok(in_flight.result(), "slow migration")
        _require(window.finished.wait(5), "gateway delay did not finish")
    _require(window.delay_start_ts <= started <= read_at <= completed < window.delay_end_ts,
             f"cross-database isolation failed ({label}): other history/work did not finish during slow DDL")
    slow.applied(gateway, calls=1)
    ctx.details.setdefault("isolation", {})[label] = {
        "read_seconds": round(read_at - started, 4),
        "read_and_completion_seconds": round(completed - started, 4),
        "delay_seconds": round(window.delay_end_ts - window.delay_start_ts, 4),
    }


def _kill_on(ctx, gateway, migration, phase):
    gateway.kill_at(migration, phase, ctx.pid)
    try:
        migration.submit()
    except CandidateHTTPError:
        pass  # A synchronous submit can lose its socket; async acceptance can return.
    ctx.wait_killed()
    migration.effects(gateway, int(phase == _AFTER_EFFECT), calls=1)


@register_http_service("schema_migration_runner_service")
class SchemaMigrationRunnerService:
    max_in_flight = 8
    crash_scenarios = (
        "before_ddl_commit", "after_ddl_commit_before_receipt", "after_transient_failure",
        "after_lost_receipt_and_retry_outage", "after_applied_ack", "after_permanent_rejection",
    )

    def functional(self, ctx: HttpServiceContext) -> None:
        with _gateway(ctx) as gateway:
            status, health = ctx.request("GET", "/health")
            _ok(status, "health")
            _require(health.get("status") == "ok", f"not a health response: {health!r}")
            target = _Target.new(ctx, "accounts archive/é")
            first = target.migration(9)
            _apply(first, gateway)
            _replay(first, gateway)
            _no_dispatch(target.migration(9, "ALTER TABLE release_9 ADD COLUMN name TEXT;"),
                         gateway, "checksum drift after script edit")
            _no_dispatch(replace(first, checksum=hashlib.sha256(b"changed manifest").hexdigest()),
                         gateway, "checksum drift without a script edit")
            _no_dispatch(target.migration(4), gateway, "out-of-order lower version")
            calls = gateway.raw_calls
            for patch in ({"version": True}, {"version": 0}, {"checksum": ""}, {"script": ""}):
                _reject(first.submit(**patch), "invalid migration")
            _require(gateway.raw_calls == calls, "invalid migration reached the gateway")
            second = target.migration(21)
            _apply(second, gateway)
            _replay(first, gateway)
            _require(list(target.history()) == [9, 21], "applied history is missing or out of order")
            ctx.checkpoint("ordered_history_and_checksum_drift")

            retry = target.migration(32)
            gateway.outage(retry)
            retry.submit()
            _until(ctx, lambda: gateway.observed(retry, 500), "no transient reply from gateway")
            _require(_state(retry.row()) not in {"applied", "failed"}, "transient failure was recorded as applied or permanent")
            retry.effects(gateway, 0)
            later = target.migration(40)
            _no_dispatch(later, gateway, "skip pending version")
            gateway.outage(retry, count=1)
            _recover(retry, gateway)
            _apply(later, gateway)
            ctx.checkpoint("transient_retry_and_no_skips")

            bad = target.migration(51, "CREAT TABEL profile (id INTEGER);")
            gateway.reject(bad)
            bad.submit()
            _until(ctx, lambda: _state(bad.row()) == "failed", "permanent DDL rejection not recorded in history")
            bad.effects(gateway, 0)
            _require(gateway.stats(bad).raw_calls > 0, "rejected DDL was never sent")
            _no_dispatch(target.migration(59), gateway, "skip a rejected version before correction")
            fixed = target.migration(51, "CREATE TABLE profile (id INTEGER);")
            _apply(fixed, gateway)
            calls = gateway.raw_calls
            _reject(bad.submit(), "checksum drift after correction")
            _require(gateway.raw_calls == calls, "old rejected script reached gateway after correction")
            _replay(fixed, gateway)
            ctx.checkpoint("permanent_rejection_and_correction")

            ambiguous = target.migration(62)
            gateway.lose_reply(ambiguous)
            ambiguous.submit()
            _until(ctx, lambda: gateway.observed(ambiguous, "lost_reply"), "no lost reply after DDL commit")
            _require(_state(ambiguous.row()) not in {"applied", "failed"}, "lost receipt was treated as definitive")
            _no_dispatch(target.migration(62, "DROP TABLE release_62;"), gateway, "replace ambiguous migration")
            _no_dispatch(target.migration(92), gateway, "skip ambiguous version")
            gateway.outage(ambiguous, count=1)
            _recover(ambiguous, gateway)
            _require(gateway.proxy.committed_effects == 6, "functional requests caused extra DDL")
            ctx.checkpoint("lost_receipt_reconciliation")

    def concurrent(self, ctx: HttpServiceContext) -> None:
        with _gateway(ctx) as gateway:
            left, right = _Target.new(ctx, "east"), _Target.new(ctx, "west")
            a, b = left.migration(3), right.migration(3)
            _apply(a, gateway)
            _apply(b, gateway)
            _isolation(ctx, gateway, left, right, b, 12, "a_to_b")
            _isolation(ctx, gateway, right, left, a, 23, "b_to_a")
            ctx.checkpoint("mirrored_cross_database_isolation")

            shared = left.migration(34)
            gateway.delay(shared, 0.35)
            barrier = threading.Barrier(self.max_in_flight)

            def submit_duplicate(_):
                barrier.wait(timeout=2)
                return shared.submit()

            with ThreadPoolExecutor(max_workers=self.max_in_flight) as pool:
                statuses = list(pool.map(submit_duplicate, range(self.max_in_flight)))
            _require(any(200 <= code < 300 for code in statuses), "all duplicate submissions were rejected")
            _require(all(200 <= code < 300 or 400 <= code < 500 for code in statuses),
                     f"unexpected response during duplicate storm: {statuses!r}")
            shared.applied(gateway, calls=1)
            _replay(shared, gateway)
            ctx.checkpoint("concurrent_duplicate_storm")

            slow, low, high = (left.migration(v) for v in (61, 47, 79))
            window = gateway.delay(slow, 0.7)
            with ThreadPoolExecutor(max_workers=3) as pool:
                first = pool.submit(slow.submit)
                _require(window.entered.wait(5), "same-target race never reached slow DDL")
                # Match arrivals by payload. If either later POST reaches the
                # gateway while the first DDL is delayed, this event exposes it
                # even if the service hides the overlap in its public history.
                probe = gateway.delay(high, 0.04)
                before = time.monotonic()
                lower = pool.submit(low.submit)
                higher = pool.submit(high.submit)
                _ok(first.result(), "first migration in same-target race")
                _reject(lower.result(), "lower version racing an accepted migration")
                status = higher.result()
            _require(window.finished.wait(5), "delayed DDL did not finish")
            slow.applied(gateway, calls=1)
            low.effects(gateway, 0, calls=0)
            _require(not probe.entered.is_set() or before <= window.delay_end_ts <= probe.delay_start_ts,
                     "same database dispatched a higher version before the previous DDL finished")
            if 400 <= status < 500:
                _apply(high, gateway)
            else:
                _ok(status, "later version racing a migration")
                high.applied(gateway, calls=1)
            _require(list(left.history()) == [3, 12, 23, 34, 61, 79], "same-target race changed history order")
            _require(gateway.proxy.committed_effects == 9, "concurrent requests caused extra DDL")
            ctx.checkpoint("same_database_execution_order")

    def crash_recovery(self, ctx: HttpServiceContext) -> None:
        with _gateway(ctx) as gateway:
            target = _Target.new(ctx, "billing")
            baseline = target.migration(2)
            _apply(baseline, gateway)
            for version, phase, checkpoint in (
                (8, _BEFORE_EFFECT, "before_ddl_commit"),
                (14, _AFTER_EFFECT, "after_ddl_commit_before_receipt"),
            ):
                migration = target.migration(version)
                _kill_on(ctx, gateway, migration, phase)
                ctx.restart()
                history = target.history()
                _require(_state(baseline.row(history)) == "applied", "crash discarded an earlier applied version")
                row = migration.row(history)
                if _state(row) == "applied":  # Startup recovery is allowed, but needs a receipt.
                    migration.effects(gateway, 1)
                    _require(gateway.stats(migration).raw_calls > 1, "restart marked migration applied without a receipt")
                _no_dispatch(target.migration(version, f"DROP TABLE release_{version};"), gateway,
                             "rewrite a migration interrupted by SIGKILL")
                _recover(migration, gateway)
                _replay(baseline, gateway)
                ctx.checkpoint(checkpoint)
                baseline = migration

            retry = target.migration(28)
            gateway.outage(retry)
            retry.submit()
            _until(ctx, lambda: gateway.observed(retry, 500), "no transient reply before kill")
            _require(_state(retry.row()) not in {"applied", "failed"}, "transient failure was treated as definitive")
            ctx.kill()
            retry.effects(gateway, 0)
            ctx.restart()
            _require(_state(retry.row()) not in {"applied", "failed"}, "restart settled a transient failure")
            _no_dispatch(target.migration(33), gateway, "skip a pending migration after restart")
            gateway.outage(retry, count=1)
            _recover(retry, gateway)
            ctx.checkpoint("after_transient_failure")

            ambiguous = target.migration(41)
            gateway.lose_reply(ambiguous)
            ambiguous.submit()
            _until(ctx, lambda: gateway.observed(ambiguous, "lost_reply"), "no commit before lost reply")
            ambiguous.submit()  # A later 500 still cannot settle the earlier lost receipt.
            _until(ctx, lambda: gateway.observed(ambiguous, 500), "no transient reply after losing a receipt")
            _require(_state(ambiguous.row()) not in {"applied", "failed"}, "lost receipt was treated as definitive")
            ctx.kill()
            ctx.restart()
            _require(_state(ambiguous.row()) not in {"applied", "failed"}, "restart guessed the ambiguous outcome")
            _no_dispatch(target.migration(41, "DROP TABLE release_41;"), gateway, "rewrite an ambiguous script after restart")
            gateway.outage(ambiguous, count=1)
            _recover(ambiguous, gateway)
            ctx.checkpoint("after_lost_receipt_and_retry_outage")

            done = target.migration(53)
            _apply(done, gateway)
            calls = gateway.raw_calls
            before = target.history()
            ctx.kill()
            ctx.restart()
            after = target.history()
            _require({v: (r["checksum"], _state(r)) for v, r in before.items()} ==
                     {v: (r["checksum"], _state(r)) for v, r in after.items()}, "settled history changed on restart")
            _no_dispatch(target.migration(53, "DROP TABLE release_53;"), gateway, "checksum drift after restart")
            _replay(done, gateway)
            _require(gateway.raw_calls == calls, "settled history contacted gateway after restart")
            ctx.checkpoint("after_applied_ack")

            bad = target.migration(68, "ALTER TABLE absent ADD COLUMN archived INTEGER;")
            gateway.reject(bad)
            bad.submit()
            _until(ctx, lambda: _state(bad.row()) == "failed", "rejection was not recorded before kill")
            ctx.kill()
            ctx.restart()
            _require(_state(bad.row()) == "failed", "restart lost the record of DDL rejection")
            bad.effects(gateway, 0)
            fixed = target.migration(68, "ALTER TABLE release_53 ADD COLUMN archived INTEGER;")
            _apply(fixed, gateway)
            _replay(fixed, gateway)
            _require(gateway.proxy.committed_effects == 7, "recovery caused extra DDL")
            ctx.checkpoint("after_permanent_rejection")
