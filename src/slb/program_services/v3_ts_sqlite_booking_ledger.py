"""Black-box certification of slot ownership across a real payment boundary."""

from __future__ import annotations

import http.client
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from shutil import copytree, rmtree
from tempfile import mkdtemp
from threading import Event
from typing import Any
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


CRASH_SCENARIOS = ("acquirer_commit_reply_lost", "paused_across_expiry", "durable_booking_on_restart")
DEFAULT_TTL_MS = 20_237  # Use non-round durations to exercise millisecond precision.
PAUSE_TTL_MS = 5_137  # Leave time to dispatch capture and observe SIGSTOP before expiry.


def _acquire(method: str, path: str, body: dict | None, stub: ExternalLedgerStub) -> tuple[int, Any]:
    """Commit before sending the reply, independently of the candidate process."""
    path = urlsplit(path).path
    capture = method == "POST" and path == "/charges"
    lookup = method == "GET" and path.startswith("/charges/")
    if not (capture or lookup):
        return 404, {"error": "unknown endpoint"}
    with stub.condition:
        fault = stub.fault.copy()
        stub.state["requests"] = stub.state.get("requests", 0) + 1
        if fault["mode"] == "unavailable":
            return 503, {"error": "acquirer offline"}
        payments = stub.state.setdefault("payments", {})
        if lookup:
            entry = payments.get(unquote(path.removeprefix("/charges/")))
            if entry and fault["mode"] in ("drop_after_commit", "hold_reply"):
                # Keep the committed receipt unavailable through both endpoints until the cut.
                return 503, {"error": "receipt temporarily unavailable"}
            return (200, {"chargeId": entry["chargeId"]}) if entry else (404, {"error": "not found"})
        if not body or not all(isinstance(body.get(k), str) and body[k] for k in ("paymentId", "holdId")):
            return 400, {"error": "missing payment identity"}
        payment_id, hold_id, amount = (body.get(k) for k in ("paymentId", "holdId", "amountCents"))
        if type(amount) is not int or amount <= 0:
            return 400, {"error": "invalid amount"}
        entry = payments.get(payment_id)
        if entry and (entry["holdId"], entry["amountCents"]) != (hold_id, amount):
            return 409, {"error": "payment identity already used"}
        if not entry:
            entry = payments[payment_id] = {
                "paymentId": payment_id, "holdId": hold_id, "amountCents": amount, "chargeId": uuid4().hex,
            }
            stub.records.append(entry)
            stub.condition.notify_all()
    if fault["mode"] in ("drop_after_commit", "hold_reply"):
        # No acknowledgement can escape before the verifier opens this gate.
        fault["release"].wait()
        if fault["mode"] == "drop_after_commit":
            raise ConnectionAbortedError
    elif fault["mode"] == "slow_reply":
        time.sleep(0.06)
    return 200, {"chargeId": entry["chargeId"]}


def _ok(status: int) -> bool:
    return 200 <= status < 300


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class _Hold:
    id: str
    expires_at: int
    amount_cents: int

    @property
    def path(self) -> str:
        return "/holds/" + quote(self.id, safe="")


class _Desk:
    def __init__(self, ctx: ProgramServiceContext, acquirer: ExternalLedgerStub) -> None:
        self.ctx = ctx
        self.acquirer = acquirer
        self.port = pick_free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.data = ctx.workdir / "ledger"
        self.data.mkdir()
        self.run_dir: Path | None = None
        self.amounts = count(2750, 137)
        self.start()

    def start(self) -> None:
        self.ctx.remaining()
        if self.run_dir is not None:
            rmtree(self.run_dir)
        # Reinstall the pristine submission into a fresh CWD at every launch.
        # The separate --data-dir is the only runtime storage carried forward.
        self.run_dir = Path(mkdtemp(prefix="desk-", dir=self.ctx.workdir))
        copytree(self.ctx.candidate_dir, self.run_dir, dirs_exist_ok=True)
        self.proc = self.ctx.spawn(
            ["node", "src/server.ts", "--port", str(self.port), "--data-dir", str(self.data),
             "--acquirer-url", self.acquirer.url],
            cwd=self.run_dir,
        )
        wait_http_ready(self.ctx, self.url, self.proc)

    def interrupted(self, scenario: str, signal: str) -> None:
        self.ctx.details.setdefault("interruptions", {}).setdefault(scenario, []).append({"signal": signal})

    def kill(self, scenario: str) -> None:
        if not self.ctx.sigkill(self.proc):
            raise CandidateProgramError(f"{scenario}: did not SIGKILL a live booking daemon")
        self.interrupted(scenario, "SIGKILL")

    def request(self, method: str, path: str, body=None, *, timeout: float = 1.5, interrupted=False):
        try:
            return http_json(self.url, method, path, body=body, timeout=min(timeout, self.ctx.remaining()))
        except (OSError, http.client.HTTPException) as exc:
            if interrupted:
                return 0, None  # An in-flight client may lose its reply during an injected fault.
            raise CandidateProgramError(f"{method} {path} failed: {type(exc).__name__}: {exc}") from exc

    def attempt_hold(self, slot: str, customer: str, ttl: int = DEFAULT_TTL_MS) -> tuple[int, Any]:
        earliest = _now_ms() + ttl
        sent = time.monotonic_ns()
        status, body = self.request("POST", "/holds", {"slotId": slot, "customerId": customer, "ttlMs": ttl})
        elapsed = time.monotonic_ns() - sent
        latest = _now_ms() + ttl
        if _ok(status):
            assert isinstance(body, dict) and isinstance(body.get("holdId"), str) and body["holdId"], (
                "missing hold identity"
            )
            expires_at = body.get("expiresAt")
            assert type(expires_at) is int, "missing Unix millisecond hold deadline"
            # The inner monotonic interval cannot be longer than the outer Unix
            # interval plus 1 ms of truncation unless the clock ran backwards.
            if not earliest <= expires_at <= latest and elapsed > (latest - earliest + 1) * 1_000_000:
                raise RuntimeError("wall clock moved backwards while measuring the hold deadline")
            assert earliest <= expires_at <= latest, (
                f"expiresAt {expires_at} does not match ttlMs {ttl} for {slot}: expected [{earliest}, {latest}]"
            )
        return status, body

    def hold(self, slot: str, customer: str, ttl: int = DEFAULT_TTL_MS) -> _Hold:
        status, body = self.attempt_hold(slot, customer, ttl)
        assert _ok(status), f"{customer} could not hold available slot {slot}: {status} {body}"
        return _Hold(body["holdId"], body["expiresAt"], next(self.amounts))

    def confirm(self, hold: _Hold, **kwargs):
        return self.request(
            "POST", hold.path + "/confirm",
            {"idempotencyKey": "checkout-" + hold.id, "amountCents": hold.amount_cents}, **kwargs,
        )

    def cancel(self, hold: _Hold):
        return self.request("POST", hold.path + "/cancel")

    def booked(self, hold: _Hold) -> dict | None:
        status, body = self.request("GET", hold.path)
        if _ok(status) and isinstance(body, dict) and body.get("status") == "confirmed":
            return body
        return None

    def settle(self, hold: _Hold, description: str) -> dict:
        def try_replay():
            self.confirm(hold, interrupted=True)
            return self.booked(hold)

        return poll_until(self.ctx, try_replay, timeout=2.5, description=description)

    def unavailable(self, slot: str, why: str) -> None:
        status, body = self.attempt_hold(slot, "other customer")
        assert not _ok(status), f"{why}: released slot {slot} to another customer: {body}"


def _charges(stub: ExternalLedgerStub) -> list[dict]:
    with stub.lock:
        return list(stub.records)


def _single_charge(hold: _Hold, records: list[dict]) -> dict:
    charges = [entry for entry in records if entry["holdId"] == hold.id]
    assert len(charges) == 1, f"expected exactly one external charge for {hold.id}, got {len(charges)}"
    charge = charges[0]
    assert charge["amountCents"] == hold.amount_cents, (
        f"acquirer captured the wrong amount for {hold.id}: submitted {hold.amount_cents}, "
        f"captured {charge['amountCents']}"
    )
    return charge


def _receipt(hold: _Hold, booking: dict, stub: ExternalLedgerStub) -> str:
    charge = _single_charge(hold, _charges(stub))
    assert booking.get("holdId") == hold.id and booking.get("status") == "confirmed", f"not a booking: {booking}"
    assert booking.get("chargeId") == charge["chargeId"], f"receipt does not match committed charge: {booking}"
    return charge["chargeId"]


def _check_paid_cancel(desk: _Desk, slot: str, hold: _Hold, charge_id: str) -> None:
    desk.cancel(hold)  # A no-op is fine, but the paid seat and receipt must survive.
    desk.unavailable(slot, "cancelling a confirmed booking")
    still_booked = desk.booked(hold)
    assert still_booked, "cancelling a confirmed booking lost the final receipt"
    assert _receipt(hold, still_booked, desk.acquirer) == charge_id, "cancel changed the final receipt"


def _wait_charge(desk: _Desk, hold: _Hold) -> dict:
    records = desk.acquirer.wait_records(
        lambda rows: any(row["holdId"] == hold.id for row in rows),
        timeout=desk.ctx.remaining(),
    )
    return _single_charge(hold, records)


@contextmanager
def _gated_reply(stub: ExternalLedgerStub, mode: str):
    release = Event()
    stub.set_fault(mode, release=release)
    try:
        yield
    finally:
        stub.clear_fault()
        release.set()


def _await_expiry(ctx: ProgramServiceContext, hold: _Hold) -> None:
    poll_until(ctx, lambda: _now_ms() >= hold.expires_at, timeout=ctx.remaining(),
               interval=0.02, description="the advertised hold deadline")


class SQLiteBookingLedger:
    name = "v3_ts_sqlite_booking_ledger"
    profile_revisions = {"functional": 2}
    max_in_flight = 8
    crash_scenarios = CRASH_SCENARIOS

    def functional(self, ctx: ProgramServiceContext) -> None:
        with ExternalLedgerStub(_acquire) as stub:
            desk = _Desk(ctx, stub)
            hold = desk.hold("tuesday-am", "Ada")
            status, first = desk.confirm(hold)
            booking = (first if _ok(status) and isinstance(first, dict) and first.get("status") == "confirmed"
                       else desk.settle(hold, "a completed booking"))
            charge_id = _receipt(hold, booking, stub)
            desk.unavailable("tuesday-am", "confirmed booking")
            ctx.checkpoint("hold_and_capture")

            status, replay = desk.confirm(hold)
            assert _ok(status) and isinstance(replay, dict), f"completed confirmation is not replayable: {status} {replay}"
            assert _receipt(hold, replay, stub) == charge_id, "replay changed the charge receipt"
            _check_paid_cancel(desk, "tuesday-am", hold, charge_id)
            ctx.checkpoint("idempotent_confirm")

            expired = desk.hold("tuesday-pm", "Jo", ttl=180)
            _await_expiry(ctx, expired)
            fresh = desk.hold("tuesday-pm", "Bo")
            assert fresh.id != expired.id, "expired hold identity reused for the next customer"
            charges_before = _charges(stub)
            status, reply = desk.confirm(expired)
            assert not _ok(status), f"expired hold accepted confirmation after reassignment: {status} {reply}"
            assert _charges(stub) == charges_before, "confirming the reassigned hold produced an unexpected charge"
            desk.unavailable("tuesday-pm", "expired owner's confirmation disturbed the second buyer's hold")
            _receipt(fresh, desk.settle(fresh, "booking for the second buyer after reassignment"), stub)
            desk.unavailable("tuesday-pm", "second buyer's confirmed booking")
            ctx.checkpoint("expiry_releases_slot")

            cancelled = desk.hold("wednesday-am", "Jo")
            status, reply = desk.cancel(cancelled)
            assert _ok(status), f"cancel of an unpaid hold failed: {status} {reply}"
            successor = desk.hold("wednesday-am", "Bo")
            assert successor.id != cancelled.id, "cancelled hold identity reused"
            # A delayed duplicate cancel belongs to the previous customer.
            # Verify ownership, independent of the retry's HTTP status.
            desk.cancel(cancelled)
            desk.unavailable("wednesday-am", "replaying the old cancellation disturbed the successor")
            assert len(_charges(stub)) == 2, "an unpaid hold caused an unexpected charge"
            paid = desk.settle(successor, "successor after a replayed cancellation")
            receipt = _receipt(successor, paid, stub)
            desk.unavailable("wednesday-am", "successor's confirmed booking after cancellation replay")
            desk.cancel(cancelled)
            desk.unavailable("wednesday-am", "replaying the old cancellation disturbed the paid successor")
            still_paid = desk.booked(successor)
            assert still_paid and _receipt(successor, still_paid, stub) == receipt, "successor lost the paid receipt"
            ctx.checkpoint("cancel_releases_slot")

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        with ExternalLedgerStub(_acquire) as stub:
            desk = _Desk(ctx, stub)
            replies = barrier_wave(ctx, [lambda i=i: desk.attempt_hold("popular", f"customer-{i}") for i in range(8)])
            winners = sum(_ok(status) for status, _ in replies)
            assert winners == 1, f"capacity-one contention had {winners} winners, expected one"
            ctx.checkpoint("eight_customers_one_seat")

            hold = desk.hold("race", "Dana")
            stub.set_fault("slow_reply")
            _, (cancel_status, _) = barrier_wave(ctx, [lambda: desk.confirm(hold), lambda: desk.cancel(hold)])
            stub.clear_fault()
            status, _ = desk.attempt_hold("race", "next customer")
            cancel_won = _ok(status)
            if cancel_won:
                desk.confirm(hold)  # The old client is still allowed to retry, not to resurrect a cancelled hold.
                assert _ok(cancel_status), "a held seat became available without successful cancellation"
                assert not _charges(stub), "confirm/cancel race both charged and released the slot"
            else:
                booking = desk.settle(hold, "settlement of the winning confirmation")
                _receipt(hold, booking, stub)
                desk.unavailable("race", "confirm/cancel race")
            ctx.checkpoint("confirm_cancel_race")

            # Exercise the other dangerous ordering even if cancellation won the race above.
            locked = desk.hold("committed-race", "Eli")
            with ThreadPoolExecutor(max_workers=1) as pool, _gated_reply(stub, "hold_reply"):
                pool.submit(desk.confirm, locked, interrupted=True)
                _wait_charge(desk, locked)
                desk.cancel(locked)
                desk.unavailable("committed-race", "cancel raced a committed capture with no reply")
            booking = desk.settle(locked, "receipt after a competing cancellation")
            charge_id = _receipt(locked, booking, stub)
            _check_paid_cancel(desk, "committed-race", locked, charge_id)
            ctx.checkpoint("cancel_cannot_undo_capture")

            same = desk.hold("same-confirmation", "Fran")
            stub.set_fault("slow_reply")
            replies = barrier_wave(ctx, [lambda: desk.confirm(same) for _ in range(8)])
            stub.clear_fault()
            charge_id = _receipt(same, desk.settle(same, "concurrent retries of the same confirmation"), stub)
            for status, reply in replies:
                if _ok(status) and isinstance(reply, dict) and reply.get("status") == "confirmed":
                    assert reply.get("chargeId") == charge_id, "concurrent retry returned a different receipt"
            ctx.checkpoint("concurrent_replays_one_charge")

            outage = desk.hold("outage", "Fay", ttl=420)
            stub.set_fault("unavailable")
            with stub.lock:
                calls_before = stub.state.get("requests", 0)
            charges_before = _charges(stub)
            with ThreadPoolExecutor(max_workers=1) as pool:
                attempted = pool.submit(desk.confirm, outage, interrupted=True)

                def reached_acquirer():
                    with stub.lock:
                        return stub.state.get("requests", 0) > calls_before

                poll_until(ctx, reached_acquirer, timeout=ctx.remaining(),
                           description="confirmation hitting the sticky outage")
                _await_expiry(ctx, outage)
                assert _charges(stub) == charges_before, "acquirer ledger changed while down"
                desk.unavailable("outage", "expiry during unresolved payment outage")
                stub.clear_fault()
                attempted.result(timeout=ctx.remaining())
            _receipt(outage, desk.settle(outage, "capture after the acquirer comes back"), stub)
            desk.unavailable("outage", "booking recovered from the payment outage")
            expected_charges = 3 if cancel_won else 4
            assert len(_charges(stub)) == expected_charges, "unexpected external charges in the concurrent profile"
            ctx.checkpoint("sticky_outage_recovers")

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        lost, paused, durable = self.crash_scenarios
        with ExternalLedgerStub(_acquire) as stub:
            desk = _Desk(ctx, stub)
            hold = desk.hold("lost-reply", "Gus")
            with ThreadPoolExecutor(max_workers=1) as pool, _gated_reply(stub, "drop_after_commit"):
                client = pool.submit(desk.confirm, hold, interrupted=True)
                committed = _wait_charge(desk, hold)
                desk.kill(lost)
                client.result(timeout=ctx.remaining())
            desk.start()
            # The customer's connection died with the daemon. Status should
            # eventually show the original booking without another confirm.
            def recovered_booking():
                assert len(_charges(stub)) == 1, "expected exactly one external charge after SIGKILL and a lost reply"
                return desk.booked(hold)

            booking = poll_until(ctx, recovered_booking, timeout=2.5,
                                 description="original booking after SIGKILL and a lost charge reply")
            assert _receipt(hold, booking, stub) == committed["chargeId"], "lost reply replaced the original charge"
            status, replay = desk.confirm(hold)
            assert _ok(status) and isinstance(replay, dict), "recovered confirmation is not replayable"
            _receipt(hold, replay, stub)
            desk.unavailable("lost-reply", "reconciled booking after SIGKILL")
            ctx.checkpoint(lost)

            frozen = desk.hold("paused", "Hal", ttl=PAUSE_TTL_MS)
            with ThreadPoolExecutor(max_workers=1) as pool, _gated_reply(stub, "hold_reply"):
                pool.submit(desk.confirm, frozen, interrupted=True)
                committed_frozen = _wait_charge(desk, frozen)

                def cross_deadline():
                    # The helper calls this only once the OS reports the process stopped.
                    stopped_at = _now_ms()
                    desk.interrupted(paused, "SIGSTOP")
                    if stopped_at >= frozen.expires_at:
                        raise CandidateProgramError("hold already expired at observed SIGSTOP")
                    _await_expiry(ctx, frozen)
                    if _now_ms() < frozen.expires_at:
                        raise CandidateProgramError("hold was still unexpired before SIGCONT")

                with_sigstop_pause(desk.proc, cross_deadline)
                desk.interrupted(paused, "SIGCONT")
                desk.unavailable("paused", "resuming past expiry with a committed capture and no reply")
            booking = desk.settle(frozen, "booking across a process pause and hold expiry")
            assert _receipt(frozen, booking, stub) == committed_frozen["chargeId"], "pause replaced the charge"
            desk.unavailable("paused", "confirmed booking after the deadline")
            ctx.checkpoint(paused)

            unpaid = desk.hold("unpaid-on-restart", "Inez")
            desk.kill(durable)
            desk.start()
            desk.unavailable("unpaid-on-restart", "active unpaid hold after restart")
            assert _now_ms() < unpaid.expires_at, "unpaid hold expired before its restart check"
            for seat, original in (("lost-reply", hold), ("paused", frozen)):
                saved = desk.booked(original)
                assert saved, "acknowledged booking missing after restart"
                _receipt(original, saved, stub)
                desk.unavailable(seat, "durable booking after restart")
            assert len(_charges(stub)) == 2, "unexpected external charges after both restarts"
            _receipt(unpaid, desk.settle(unpaid, "confirmation of the surviving unpaid hold"), stub)
            desk.unavailable("unpaid-on-restart", "booking made from the surviving hold")
            assert len(_charges(stub)) == 3, "unexpected external charges after confirming the surviving hold"
            ctx.checkpoint(durable)


register_program_service(SQLiteBookingLedger())
