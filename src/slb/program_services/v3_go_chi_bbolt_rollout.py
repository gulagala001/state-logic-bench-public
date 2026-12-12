"""Exercise the operator API against an independent, irreversible traffic ledger."""

from __future__ import annotations

import http.client
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

from slb.program_services import register_program_service
from slb.program_services._v3_helpers import (
    ExternalLedgerStub,
    barrier_wave,
    http_json,
    pick_free_port,
    poll_until,
    wait_http_ready,
    with_sigstop_pause,
)
from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext

_FIELDS = {
    "service": str, "rollout_id": str, "stable_version": str, "target_version": str,
    "percent": int, "revision": int, "idempotency_key": str,
}
_COMMIT_RESULTS = ("committed", "reply_lost")


def _ok(status: int) -> bool:
    return 200 <= status < 300


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise CandidateProgramError(message)


class _ClusterStub(ExternalLedgerStub):
    def __init__(self) -> None:
        super().__init__(_cluster)
        self.baselines: dict[str, str] = {}
        self.holds: set[tuple[str, str, int]] = set()

    def baseline(self, service: str) -> str:
        with self.condition:
            if service not in self.baselines:
                self.baselines[service] = uuid4().hex
            return self.baselines[service]

    @contextmanager
    def hold_apply(self, rollout: dict[str, Any], percent: int) -> Iterator[Callable[[], None]]:
        key = (rollout["service"], rollout["rollout_id"], percent)

        def release() -> None:
            with self.condition:
                self.holds.discard(key)
                self.condition.notify_all()

        with self.condition:
            self.holds.add(key)
        try:
            yield release
        finally:
            release()


def _cluster(method: str, path: str, body: dict[str, Any] | None, stub: _ClusterStub) -> tuple[int, Any]:
    # Independent from the rollout state machine: this accepts monotone writes
    # even if their weights or target are wrong. The verifier checks those later.
    path = urlsplit(path).path
    if method == "GET" and path.startswith("/state/"):
        service = unquote(path[len("/state/"):])
        baseline = stub.baseline(service)
        with stub.condition:
            if stub.fault.get("service") == service and stub.fault["mode"] == "state_unavailable":
                status, state = 503, {"error": "temporary state outage"}
            else:
                status, state = 200, stub.state.get(service, dict(
                    service=service, rollout_id="", stable_version=baseline, target_version="",
                    percent=0, revision=0, idempotency_key="",
                ))
            stub.records.append({"kind": "read", "service": service, "status": status,
                                 "revision": state.get("revision")})
            stub.condition.notify_all()
            return status, state
    if method != "POST" or path != "/apply":
        return 404, {"error": "unknown cluster route"}

    def outcome(result: str, status: int, response: Any) -> tuple[int, Any]:
        # Caller holds the condition (across both the log and the state change).
        stub.records.append({"kind": "apply", "result": result, "at": time.monotonic(), "change": body})
        stub.condition.notify_all()
        return status, response

    with stub.condition:
        if (body is None or any(type(body.get(k)) is not typ for k, typ in _FIELDS.items())
                or any(not body[k] for k in ("service", "rollout_id", "idempotency_key"))
                or not 0 <= body["percent"] <= 100):
            return outcome("invalid", 400, {"error": "invalid apply"})
        body = {k: body[k] for k in _FIELDS}
        service, key = body["service"], body["idempotency_key"]

        def mode() -> str:
            return stub.fault["mode"] if stub.fault.get("service") == service else "ok"

        hold_key = (service, body["rollout_id"], body["percent"])
        if hold_key in stub.holds:
            stub.records.append({"kind": "held", "change": body})
            stub.condition.notify_all()
            stub.condition.wait_for(lambda: hold_key not in stub.holds)
        for row in stub.records:
            if row["kind"] == "apply" and row["result"] in _COMMIT_RESULTS:
                previous = row["change"]
                if previous["service"] == service and previous["idempotency_key"] == key:
                    if body == previous:
                        return outcome("duplicate", 200, previous)
                    return outcome("conflict", 409, {"error": "idempotency key reused"})
        previous = stub.state.get(service)
        if body["revision"] <= (previous["revision"] if previous else 0):
            return outcome("stale", 409, {"error": "stale cluster revision"})
        if mode() == "state_unavailable" or (
            mode() == "sticky_503" and stub.fault.get("percent", body["percent"]) == body["percent"]
        ):
            return outcome("unavailable", 503, {"error": "temporary apply outage"})
        if mode() == "drop_before_commit" and body["percent"] == stub.fault["percent"]:
            stub.fault = {"mode": "ok"}
            outcome("reply_lost_before_commit", 0, None)
            raise ConnectionAbortedError
        stub.state[service] = body
        if mode() == "drop_after_commit" and body["percent"] == stub.fault["percent"]:
            # Once committed, briefly deny receipt reads as well. Their failure
            # isn't negative evidence and must not permit another physical POST.
            stub.fault = {"mode": "state_unavailable", "service": service}
            outcome("reply_lost", 200, body)
            raise ConnectionAbortedError
        return outcome("committed", 200, body)


class _Session:
    def __init__(self, ctx: ProgramServiceContext, stub: _ClusterStub):
        self.ctx, self.stub = ctx, stub
        self.binary = ctx.build_go_binary()
        self.port = pick_free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.data = ctx.workdir / "rollout-data"
        self.data.mkdir()
        self.nonce = uuid4().hex[:10]
        self.proc = self.start()

    def start(self):
        proc = self.ctx.spawn([
            str(self.binary), "--port", str(self.port), "--data-dir", str(self.data),
            "--cluster-url", self.stub.url,
        ])
        wait_http_ready(self.ctx, self.url, proc)
        return proc

    def kill(self) -> None:
        _require(self.ctx.sigkill(self.proc), "expected to kill a live orchestrator with SIGKILL")

    def payload(self, service: str, label: str, stages: list[int]) -> dict[str, Any]:
        service = f"{service}-{self.nonce}"
        self.stub.baseline(service)
        return dict(service=service, rollout_id=f"{label}-{self.nonce}",
                    target_version=f"release-{label}-{self.nonce}", stages=stages)

    def call(self, method: str, path: str, body: Any = None, *, may_disconnect: bool = False):
        try:
            return http_json(self.url, method, path, body=body,
                             timeout=min(8, self.ctx.remaining()))
        except (OSError, http.client.HTTPException) as exc:
            if may_disconnect:
                return 0, None
            raise CandidateProgramError(f"{method} {path}: {exc}") from exc

    def create(self, rollout: dict[str, Any]) -> int:
        return self.call("POST", "/rollouts", rollout)[0]

    def path(self, rollout: dict[str, Any]) -> str:
        return "/rollouts/" + quote(rollout["rollout_id"], safe="")

    def action(self, rollout: dict[str, Any], action: str, body: Any = None, **kwargs: Any) -> int:
        return self.call("POST", f"{self.path(rollout)}/{action}", body, **kwargs)[0]

    def accept(self, rollout: dict[str, Any], action: str, body: Any = None) -> None:
        status = self.action(rollout, action, body)
        _require(_ok(status), f"{action} for {rollout['rollout_id']} was not acknowledged (HTTP {status})")

    def wait(self, rollout: dict[str, Any], status: str, percent: int) -> dict[str, Any]:
        def settled():
            code, body = self.call("GET", self.path(rollout))
            if _ok(code) and isinstance(body, dict) and (body.get("status"), body.get("percent")) == (status, percent):
                _require(type(body["percent"]) is int and all(body.get(k) == v for k, v in rollout.items()),
                         f"rollout identity or stage list changed: {body!r}")
                return body
            return None

        return poll_until(self.ctx, settled, timeout=self.ctx.remaining(),
                          description=f"{rollout['rollout_id']} to be {status} at {percent}%")

    def watch(
        self, rollout: dict[str, Any], kind: str, percent: int, *, result: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        def matches(row: dict[str, Any]) -> bool:
            change = row.get("change")
            return (row["kind"] == kind and change is not None and change.get("service") == rollout["service"]
                    and change.get("rollout_id") == rollout["rollout_id"] and change.get("percent") == percent
                    and (result is None or row.get("result") == result))

        event = result if result is not None else kind
        return self.wait_ledger(matches, f"external {event} for {rollout['rollout_id']} at {percent}%")

    def wait_ledger(
        self, matches: Callable[[dict[str, Any]], bool], description: str, *, since: int = 0,
    ) -> tuple[int, dict[str, Any]]:
        try:
            rows = self.stub.wait_records(lambda rows: any(map(matches, rows[since:])), timeout=self.ctx.remaining())
        except CandidateProgramError as exc:
            raise CandidateProgramError(f"{description}: {exc}") from exc
        return next((i, rows[i]) for i in range(since, len(rows)) if matches(rows[i]))

    def wait_receipt(self, service: str, revision: int, *, since: int) -> int:
        index, _ = self.wait_ledger(
            lambda row: row["kind"] == "read" and row["service"] == service
            and row["status"] == 200 and row["revision"] == revision,
            f"authoritative cluster read for {service} at revision {revision}", since=since,
        )
        return index

    def ledger(self) -> list[dict[str, Any]]:
        with self.stub.condition:
            return list(self.stub.records)

    def clean(self) -> None:
        illicit = [r for r in self.ledger() if r["kind"] == "apply"
                   and r["result"] not in (*_COMMIT_RESULTS, "unavailable", "reply_lost_before_commit")]
        _require(not illicit, f"unexpected cluster applies (duplicate, stale or invalid): {illicit[:4]!r}")

    def trace(self, rollout: dict[str, Any], percents: list[int], *, baseline: str | None = None) -> None:
        self.clean()
        rows = [r["change"] for r in self.ledger() if r["kind"] == "apply"
                and r["result"] in _COMMIT_RESULTS and r["change"]["rollout_id"] == rollout["rollout_id"]]
        service = rollout["service"]
        if baseline is None:
            baseline = self.stub.baseline(service)
        expected = [(service, baseline, rollout["target_version"] if p else "", p) for p in percents]
        actual = [(r["service"], r["stable_version"], r["target_version"], r["percent"]) for r in rows]
        _require(actual == expected, f"unexpected cluster applies for {rollout['rollout_id']}: {actual!r}; expected {expected!r}")

    def accepted_create(self, rollout: dict[str, Any]) -> None:
        status = self.create(rollout)
        _require(_ok(status), f"create {rollout['rollout_id']} was not acknowledged (HTTP {status})")

    def ramp(self, rollout: dict[str, Any], percent: int) -> None:
        self.accept(rollout, "health", {"healthy": True})
        self.accept(rollout, "promote")
        self.wait(rollout, "completed" if percent == 100 else "active", percent)

    @contextmanager
    def scenario(self, name: str):
        with self.stub.condition:
            start = len(self.stub.records)
        try:
            yield
        except CandidateProgramError as exc:
            raise CandidateProgramError(f"{name}: {exc}") from exc
        else:
            self.ctx.checkpoint(name)
        finally:
            rows = self.ledger()[start:]
            self.ctx.details.setdefault("audit", {})[name] = rows if len(rows) <= 100 else rows[:50] + rows[-50:]


class _RolloutSpec:
    name = "v3_go_chi_bbolt_rollout"
    profile_revisions = {"functional": 2}
    max_in_flight = 8
    crash_scenarios = ("lost_reply", "lost_reply_before_commit", "durable_outage", "paused_transitions")

    def functional(self, ctx: ProgramServiceContext) -> None:
        with _ClusterStub() as stub:
            s = _Session(ctx, stub)
            with s.scenario("staged_promotion"):
                first = s.payload("edge", "first", [10, 50, 100])
                s.accepted_create(first)
                s.wait(first, "active", 10)
                s.accepted_create(first)
                changed = {**first, "target_version": "different-release"}
                _require(not _ok(s.create(changed)), "reusing a rollout ID replaced its creation request")
                s.action(first, "promote")  # no signal yet
                s.accept(first, "health", {"healthy": True})
                s.accept(first, "health", {"healthy": False})
                s.action(first, "promote")  # superseded health is not permission
                s.trace(first, [10])
                s.ramp(first, 50)
                s.action(first, "promote")  # the signal at 10 cannot authorize 100
                s.trace(first, [10, 50])
                s.ramp(first, 100)
                s.action(first, "abort")
                s.wait(first, "completed", 100)
                s.trace(first, [10, 50, 100])

            with s.scenario("abort_and_baseline"):
                second = s.payload("edge", "second", [15, 65, 100])
                baseline = first["target_version"]
                s.accepted_create(second)
                s.wait(second, "active", 15)
                s.ramp(second, 65)
                s.accept(second, "health", {"healthy": True})
                s.accept(second, "abort")
                s.wait(second, "aborted", 0)
                s.action(second, "promote")
                s.action(second, "health", {"healthy": True})
                s.action(second, "promote")
                s.action(second, "abort")
                s.accepted_create(second)  # retries must not revive a terminal rollout
                third = s.payload("edge", "third", [25, 100])
                s.accepted_create(third)
                s.wait(third, "active", 25)
                # A delayed retry identifies its original rollout even when
                # the service has since been reserved by a different release.
                s.accepted_create(second)
                rival = s.payload("edge", "rival", [20, 100])
                _require(not _ok(s.create(rival)), "admitted a competing rollout after terminal replay")
                s.wait(third, "active", 25)
                s.trace(third, [25], baseline=baseline)
                s.trace(second, [15, 65, 0], baseline=baseline)
                s.wait(second, "aborted", 0)
                s.trace(first, [10, 50, 100])
                s.trace(rival, [])

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        with _ClusterStub() as stub:
            s = _Session(ctx, stub)
            with s.scenario("exclusive_service"):
                candidates = [s.payload("api", f"candidate-{i}", [12, 45, 100]) for i in range(6)]
                peer = s.payload("worker", "peer", [32, 100])
                wave = [*candidates, candidates[0], peer]
                scores = barrier_wave(ctx, [lambda r=r: s.create(r) for r in wave])
                winners = {r["rollout_id"] for r, code in zip(wave[:-1], scores[:-1], strict=True) if _ok(code)}
                _require(len(winners) <= 1, "more than one active rollout was acknowledged")
                _require(len(winners) == 1 and _ok(scores[-1]), "create wave did not admit one rollout per service")
                winner = next(r for r in candidates if r["rollout_id"] in winners)
                s.wait(winner, "active", 12)
                s.wait(peer, "active", 32)
                s.accepted_create(winner)
                s.trace(winner, [12])
                s.trace(peer, [32])
                for r in candidates:
                    if r != winner:
                        s.trace(r, [])
                s.ramp(peer, 100)

            with s.scenario("abort_promote_race"):
                s.ramp(winner, 45)
                s.accept(winner, "health", {"healthy": True})

                def abort():
                    code = s.action(winner, "abort")
                    return code, time.monotonic()

                abort_results = barrier_wave(ctx, [abort] * 3 + [lambda: s.action(winner, "promote")] * 5)[:3]
                acks = [stamp for code, stamp in abort_results if _ok(code)]
                if acks:
                    s.wait(winner, "aborted", 0)
                    late = [r for r in s.ledger() if r["kind"] == "apply" and r["at"] >= min(acks)
                            and r["change"] and r["change"].get("rollout_id") == winner["rollout_id"]
                            and r["change"].get("percent") == 100]
                    _require(not late, "final promotion reached the cluster after abort acknowledgment")
                    s.trace(winner, [12, 45, 0])
                    baseline = stub.baseline(winner["service"])
                else:
                    s.wait(winner, "completed", 100)
                    s.trace(winner, [12, 45, 100])
                    baseline = winner["target_version"]
                # Refusing both operations or permanently retaining ownership isn't safe progress.
                next_rollout = s.payload("api", "successor", [20, 100])
                s.accepted_create(next_rollout)
                s.wait(next_rollout, "active", 20)
                s.trace(next_rollout, [20], baseline=baseline)
                s.trace(winner, [12, 45, 0 if acks else 100])

            with s.scenario("abort_inflight"):
                r = s.payload("frontend", "inflight", [14, 57, 100])
                unrelated = s.payload("search", "independent", [24, 100])
                rival = s.payload("frontend", "after-abort", [21, 100])
                s.accepted_create(r)
                s.wait(r, "active", 14)
                s.accept(r, "health", {"healthy": True})
                with ThreadPoolExecutor(max_workers=1) as pool:
                    with stub.hold_apply(r, 57):
                        promotion = pool.submit(s.action, r, "promote")
                        s.watch(r, "held", 57)
                        s.accepted_create(unrelated)
                        s.watch(unrelated, "apply", 24, result="committed")
                        # Abort has to accept responsibility for rollback even if
                        # the attempt at 57% later reaches the cluster.
                        stub.set_fault("sticky_503", service=r["service"], percent=0)
                        s.accept(r, "abort")
                    promotion.result(timeout=ctx.remaining())
                # Let the outstanding request land after abort acknowledged,
                # then require rollback to undo it before ownership transfers.
                s.watch(r, "apply", 57, result="committed")
                s.watch(r, "apply", 0, result="unavailable")
                _require(not _ok(s.create(rival)), "another rollout was admitted before in-flight abort settled")
                s.action(r, "health", {"healthy": True})
                s.action(r, "promote")
                stub.clear_fault()
                s.watch(r, "apply", 0, result="committed")
                s.wait(r, "aborted", 0)
                s.action(r, "health", {"healthy": True})
                s.action(r, "promote")
                s.accepted_create(rival)
                s.wait(rival, "active", 21)
                s.trace(r, [14, 57, 0])
                s.trace(rival, [21])
                s.trace(unrelated, [24])

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        with _ClusterStub() as stub:
            s = _Session(ctx, stub)
            with s.scenario("lost_reply"):
                r = s.payload("router", "reply", [10, 50, 100])
                s.accepted_create(r)
                s.wait(r, "active", 10)
                s.accept(r, "health", {"healthy": True})
                stub.set_fault("drop_after_commit", service=r["service"], percent=50)
                # Kill at external commit, without depending on when the API replies.
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(s.action, r, "promote", may_disconnect=True)
                    lost, receipt = s.watch(r, "apply", 50, result="reply_lost")
                    s.kill()
                    pending.result(timeout=ctx.remaining())
                revision = receipt["change"]["revision"]
                s.proc = s.start()
                stub.clear_fault()
                s.wait_receipt(r["service"], revision, since=lost + 1)
                s.wait(r, "active", 50)
                s.trace(r, [10, 50])
                s.ramp(r, 100)
                s.trace(r, [10, 50, 100])

            with s.scenario("lost_reply_before_commit"):
                r = s.payload("metrics", "no-commit", [11, 54, 100])
                s.accepted_create(r)
                s.wait(r, "active", 11)
                s.accept(r, "health", {"healthy": True})
                with stub.condition:
                    revision = stub.state[r["service"]]["revision"]
                stub.set_fault("drop_before_commit", service=r["service"], percent=54)
                s.accept(r, "promote")
                lost, _ = s.watch(r, "apply", 54, result="reply_lost_before_commit")
                predecessor = s.wait_receipt(r["service"], revision, since=lost + 1)
                committed, _ = s.watch(r, "apply", 54, result="committed")
                _require(predecessor < committed, "retry did not follow the unchanged cluster receipt")
                s.wait(r, "active", 54)
                s.trace(r, [11, 54])
                s.ramp(r, 100)
                s.trace(r, [11, 54, 100])

            with s.scenario("durable_outage"):
                r = s.payload("cache", "outage", [18, 100])
                other = s.payload("indexer", "unaffected", [21, 100])
                rival = s.payload("cache", "rival", [22, 100])
                stub.set_fault("sticky_503", service=r["service"])
                s.accepted_create(r)
                s.watch(r, "apply", 18, result="unavailable")
                _require(not _ok(s.create(rival)), "another rollout was admitted during an unconfirmed first apply")
                s.accepted_create(other)
                s.wait(other, "active", 21)
                s.kill()
                s.proc = s.start()
                stub.clear_fault()
                # Watch the external ledger before touching the rollout API:
                # polling GET must not be what causes recovery to happen.
                s.watch(r, "apply", 18, result="committed")
                s.wait(r, "active", 18)
                s.trace(r, [18])

                s.accept(r, "health", {"healthy": True})
                stub.set_fault("sticky_503", service=r["service"])
                s.accept(r, "abort")
                s.action(r, "promote")
                _require(not _ok(s.create(rival)), "another rollout was admitted during pending rollback")
                s.ramp(other, 100)
                s.kill()
                s.proc = s.start()
                _require(not _ok(s.create(rival)), "pending rollback lost ownership across restart")
                stub.clear_fault()
                s.watch(r, "apply", 0, result="committed")
                s.wait(r, "aborted", 0)
                s.accepted_create(rival)
                s.wait(rival, "active", 22)
                s.trace(r, [18, 0])
                attempts = [row["change"]["percent"] for row in s.ledger()
                            if row["kind"] == "apply" and row["change"]
                            and row["change"]["rollout_id"] == r["rollout_id"]]
                _require(set(attempts) <= {0, 18}, "promotion attempted after rollback was acknowledged")
                s.trace(rival, [22])
                s.trace(other, [21, 100])

            with s.scenario("paused_transitions"):
                r = s.payload("proxy", "pause", [16, 58, 100])
                s.accepted_create(r)
                s.wait(r, "active", 16)
                s.accept(r, "health", {"healthy": True})
                with ThreadPoolExecutor(max_workers=2) as pool:
                    with stub.hold_apply(r, 58) as release:
                        first = pool.submit(s.action, r, "promote")
                        s.watch(r, "held", 58)
                        arrivals = [threading.Event() for _ in range(self.max_in_flight - 1)]

                        def again(arrived: threading.Event):
                            arrived.set()
                            return s.action(r, "promote")

                        def release_while_paused():
                            wave = pool.submit(barrier_wave, ctx, [lambda e=e: again(e) for e in arrivals])
                            for e in arrivals:
                                _require(e.wait(timeout=min(2, ctx.remaining())), "competing promotions did not start")
                            release()
                            s.watch(r, "apply", 58, result="committed")
                            return wave

                        wave = with_sigstop_pause(s.proc, release_while_paused)
                    first.result(timeout=ctx.remaining())
                    wave.result(timeout=ctx.remaining())
                s.wait(r, "active", 58)
                s.trace(r, [16, 58])
                s.ramp(r, 100)
                s.trace(r, [16, 58, 100])


register_program_service(_RolloutSpec())
