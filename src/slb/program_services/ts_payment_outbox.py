"""Black-box acquirer journal and process fault injection for payment settlement."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from slb.program_services import register_program_service

if TYPE_CHECKING:
    from slb.v2.track_c_program import ProgramServiceContext


@dataclass(frozen=True)
class Order:
    id: str
    account: str
    amount: int


@dataclass(frozen=True)
class Movement:
    operation: str
    order: Order
    transaction_id: str
    charge_id: str | None

    def response(self):
        return {"status": "succeeded", "transactionId": self.transaction_id}


@dataclass
class Gate:
    # No clock-based guessing about when a socket reached the desired boundary.
    reached: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    completed: threading.Event = field(default_factory=threading.Event)


@dataclass(frozen=True)
class Fault:
    kind: str
    gate: Gate | None = None
    sticky: bool = False


class _Acquirer:
    def __init__(self):
        self.lock = threading.Lock()
        self.journal: list[Movement] = []
        self.keys: dict[str, Movement] = {}
        self.transactions: dict[tuple[str, str], Movement] = {}
        self.attempts: list[tuple[str, str, str]] = []
        self.plans: dict[tuple[str, str, str], deque[Fault]] = defaultdict(deque)
        self.gates: list[Gate] = []

    def inject(self, method, operation, order, kind, *, sticky=False):
        gate = Gate()
        with self.lock:
            self.gates.append(gate)
            self.plans[method, operation, order.id].append(Fault(kind, gate, sticky))
        return gate

    def request(self, method, operation, ref):
        with self.lock:
            address = (method, operation, ref)
            self.attempts.append(address)
            plan = self.plans.get(address)
            if not plan:
                return Fault("none")
            return plan[0] if plan[0].sticky else plan.popleft()

    def count(self, method, operation, order):
        with self.lock:
            return self.attempts.count((method, operation, order.id))

    def read(self, operation, ref):
        with self.lock:
            movement = self.transactions.get((operation, ref))
        return (200, movement.response()) if movement else (404, {"error": "no transaction"})

    def mutate(self, operation, order, charge_id, key):
        with self.lock:
            prior = self.keys.get(key)
            if prior:
                if (prior.operation, prior.order, prior.charge_id) != (operation, order, charge_id):
                    return 409, {"error": "key reused with different payment details"}
                return 200, prior.response()
            if operation == "refund":
                charge = self.transactions.get(("charge", order.id))
                if not charge or charge.transaction_id != charge_id or charge.order != order:
                    return 409, {"error": "refund must reference the original full charge"}
            movement = Movement(operation, order, f"acq-{len(self.journal) + 1:05d}", charge_id)
            self.keys[key] = movement
            self.journal.append(movement)
            self.transactions.setdefault((operation, order.id), movement)
            return 200, movement.response()

    def movements(self):
        with self.lock:
            return tuple(self.journal)

    def release_all(self):
        with self.lock:
            for gate in self.gates:
                gate.release.set()

    def clear_outage(self):
        with self.lock:
            self.plans.clear()
        self.release_all()


class _AcquirerHTTP(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _json(self, code, data):
        payload = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _drop(self):
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    @staticmethod
    def _pause(fault):
        fault.gate.reached.set()
        fault.gate.release.wait()

    def _execute(self, method, operation, ref, action):
        fault = self.server.acquirer.request(method, operation, ref)
        try:
            if fault.kind == "unavailable":
                fault.gate.reached.set()
                return self._json(503, {"error": "temporarily unavailable"})
            if fault.kind in ("before", "timeout"):
                self._pause(fault)
                if fault.kind == "timeout":
                    return self._drop()
            result = action()
            if fault.kind == "after":
                self._pause(fault)
            if fault.kind in ("drop", "after"):
                fault.gate.reached.set()
                return self._drop()
            self._json(*result)
        except (BrokenPipeError, ConnectionResetError):
            # The client may have been killed or timed out after the request landed.
            pass
        finally:
            if fault.gate:
                fault.gate.completed.set()

    def do_GET(self):
        fields = urlsplit(self.path).path.split("/")
        if len(fields) != 4 or fields[1] != "transactions" or fields[3] not in ("charge", "refund"):
            return self._json(404, {"error": "unknown route"})
        ref, operation = unquote(fields[2]), fields[3]
        self._execute("GET", operation, ref, lambda: self.server.acquirer.read(operation, ref))

    def do_POST(self):
        operation = {"/charges": "charge", "/refunds": "refund"}.get(self.path)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384 or not operation:
                raise ValueError("invalid route or body size")
            self.connection.settimeout(4)
            data = json.loads(self.rfile.read(length))
            ref, account, amount = data["reference"], data["account"], data["amount"]
            charge_id = data.get("chargeId")
            key = self.headers.get("Idempotency-Key")
            if not isinstance(ref, str) or not ref or not isinstance(account, str) or not account:
                raise ValueError("invalid reference or account")
            if type(amount) is not int or amount <= 0 or not key:
                raise ValueError("invalid amount or idempotency key")
        except (KeyError, ValueError, TypeError, AttributeError, TimeoutError):
            return self._json(400, {"error": "invalid payment request"})
        order = Order(ref, account, amount)
        self._execute("POST", operation, ref, lambda: self.server.acquirer.mutate(operation, order, charge_id, key))


@contextmanager
def _gateway():
    acquirer = _Acquirer()
    with _AcquirerHTTP(("127.0.0.1", 0), _Handler) as server:
        server.acquirer = acquirer
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield acquirer, f"http://127.0.0.1:{server.server_port}"
        finally:
            acquirer.release_all()
            server.shutdown()
            thread.join()


class _Session:
    def __init__(self, ctx, name, url):
        self.ctx = ctx
        self.root = ctx.workdir / name
        self.root.mkdir()
        self.env = {"LEDGER_DIR": str(self.root), "PAYMENT_GATEWAY_URL": url}
        self.argv = ["node", "cli.ts"]
        self.workers = {}

    def command(self, *args, reject=False):
        res = self.ctx.run_raw([*self.argv, *map(str, args)], cwd=self.ctx.candidate_dir, env=self.env, timeout=4)
        if reject:
            assert res.returncode > 0, f"{args}: expected a command error, got rc={res.returncode}: {res.stdout[-300:]}"
            return None
        assert res.returncode == 0, f"{args}: command failed: {res.stderr[-650:]}"
        try:
            result = json.loads(res.stdout)
        except ValueError as exc:
            raise AssertionError(f"{args}: expected a JSON receipt, got {res.stdout[-350:]!r}") from exc
        assert isinstance(result, dict), f"{args}: receipt is not a JSON object"
        return result

    def submit(self, order):
        return self.command("submit", order.id, order.account, order.amount)

    def worker(self):
        # No stdout pipe backpressure, including when a worker is deliberately stopped.
        # Keep logs outside the ledger, and read a bounded tail on early exit.
        self.ctx.remaining()
        log = self.root.parent / f"{self.root.name}-worker-{len(self.workers)}.log"
        with log.open("wb") as output:
            proc = subprocess.Popen([*self.argv, "run"], cwd=self.ctx.candidate_dir,
                                    env={**self.ctx._base_env(), **self.env}, stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=output, start_new_session=True)
        self.workers[proc] = log
        return proc

    def assert_running(self):
        for proc, log in self.workers.items():
            if proc.poll() is not None:
                with log.open("rb") as output:
                    output.seek(max(0, log.stat().st_size - 900))
                    tail = output.read().decode(errors="replace")
                raise AssertionError(f"settlement daemon exited (rc={proc.returncode}): {tail}")

    def kill(self, proc):
        assert self.ctx.sigkill(proc) and proc.returncode == -signal.SIGKILL, "expected a live worker to die by SIGKILL"
        del self.workers[proc]

    def close(self):
        for proc in self.workers:
            self.ctx.sigkill(proc)
        self.workers.clear()

    def until(self, condition, failure, *, seconds=7):
        end = time.monotonic() + min(self.ctx.remaining(), seconds)
        while time.monotonic() < end:
            self.assert_running()
            if result := condition():
                return result
            time.sleep(0.035)
        raise AssertionError(failure() if callable(failure) else failure)

    def at(self, event, failure):
        self.until(event.is_set, failure)

    def settled(self, orders, status, label):
        latest = {}

        def observed():
            for order in orders:
                latest[order] = self.command("get", order.id)
                _receipt(latest[order], order)
            return all(r["status"] == status for r in latest.values())

        self.until(observed, lambda: f"{label}: did not converge to {status}: {latest}")
        return latest


@contextmanager
def _session(ctx, name):
    with _gateway() as (acquirer, url):
        session = _Session(ctx, name, url)
        try:
            yield session, acquirer
        finally:
            acquirer.release_all()
            session.close()


def _receipt(receipt, order, status=None):
    assert (receipt.get("id"), receipt.get("account"), receipt.get("amount")) == (order.id, order.account, order.amount), (
        f"receipt identity or amount changed for {order}: {receipt}"
    )
    assert type(receipt["amount"]) is int, f"amount must be an integer: {receipt}"
    for field in ("chargeId", "refundId"):
        assert field in receipt and (receipt[field] is None or (isinstance(receipt[field], str) and receipt[field])), (
            f"missing or invalid {field}: {receipt}"
        )
    assert receipt.get("status") in ("pending", "processing", "charged", "canceled", "refund_pending", "refunding", "refunded"), (
        f"invalid status: {receipt}"
    )
    if status:
        assert receipt["status"] == status, f"{order.id}: expected {status}, got {receipt}"


def _exact_journal(acquirer, charged, refunded=(), *, label):
    journal = acquirer.movements()
    expected = {("charge", order) for order in charged} | {("refund", order) for order in refunded}
    postings = {(entry.operation, entry.order): entry for entry in journal}
    assert set(postings) == expected and len(journal) == len(expected), (
        f"{label}: acquirer must record each expected money movement exactly once; got {journal}"
    )
    for order in refunded:
        assert postings["refund", order].charge_id == postings["charge", order].transaction_id
    return postings


def _matched(postings, order, receipt):
    for operation in ("charge", "refund"):
        entry = postings.get((operation, order))
        assert receipt[f"{operation}Id"] == (entry.transaction_id if entry else None), (
            f"{order.id}: local receipt disagrees with the acquirer: {receipt}"
        )


class _PaymentOutbox:
    name = "ts_payment_outbox"
    max_in_flight = 8
    crash_scenarios = ("A_committed_reply_lost", "B_killed_before_dispatch", "C_frozen_owner_returns", "D_outage_backlog")

    def functional(self, ctx: ProgramServiceContext) -> None:
        with _session(ctx, "functional") as (s, g):
            sale = Order("web order/é 408", "market:west", 4387)
            lost = Order("checkout#865", "market:east", 12995)
            canceled = Order("abandoned-416", "market:west", 790)
            s.command("get", "never-submitted", reject=True)
            s.command("submit", "invalid-cents", "market:east", "1.25", reject=True)
            pending = s.submit(sale)
            _receipt(pending, sale, "pending")
            assert s.submit(sale) == s.command("get", sale.id) == pending
            _receipt(s.submit(canceled), canceled, "pending")
            canceled_receipt = s.command("cancel", canceled.id)
            _receipt(canceled_receipt, canceled, "canceled")
            assert s.command("cancel", canceled.id) == s.submit(canceled) == canceled_receipt
            _exact_journal(g, [], label="submit and cancel are local operations")
            ctx.checkpoint("queued_and_canceled")

            s.worker()
            normal = s.settled([sale], "charged", "normal charge")[sale]
            _matched(_exact_journal(g, [sale], label="normal charge"), sale, normal)
            assert s.submit(sale) == normal
            ctx.checkpoint("normal_charge")

            charge_drop = g.inject("POST", "charge", lost, "drop")
            s.submit(lost)
            charges = s.settled([sale, lost], "charged", "ambiguous charge")
            assert charge_drop.reached.is_set(), "missing post-commit disconnect on ambiguous charge"
            assert g.count("GET", "charge", lost) >= 2, "ambiguous charge was not reconciled by lookup"
            journal = _exact_journal(g, [sale, lost], label="charge with response lost")
            for order, receipt in charges.items():
                _matched(journal, order, receipt)
                assert s.submit(order) == receipt
            s.command("submit", sale.id, sale.account, sale.amount + 1, reject=True)
            s.command("submit", sale.id, lost.account, sale.amount, reject=True)
            # cancel after dispatch/charge must never erase the charge; accept either a CLI error
            # or returning the unchanged non-canceled receipt (matching starter/ledger.ts).
            cancel_res = s.ctx.run_raw([*s.argv, "cancel", sale.id], cwd=s.ctx.candidate_dir, env=s.env, timeout=4)
            if cancel_res.returncode == 0:
                cancel_rec = json.loads(cancel_res.stdout)
                _receipt(cancel_rec, sale, "charged")
            assert s.command("get", sale.id) == charges[sale]
            refund_res = s.ctx.run_raw([*s.argv, "refund", canceled.id], cwd=s.ctx.candidate_dir, env=s.env, timeout=4)
            if refund_res.returncode == 0:
                refund_rec = json.loads(refund_res.stdout)
                _receipt(refund_rec, canceled, "canceled")
            assert s.command("get", canceled.id) == canceled_receipt
            ctx.checkpoint("charges_and_replays")

            refund_drop = g.inject("POST", "refund", lost, "drop")
            for _ in range(3):
                receipt = s.command("refund", lost.id)
                _receipt(receipt, lost)
                assert receipt["status"] in {"refund_pending", "refunding", "refunded"}
            receipt = s.settled([lost], "refunded", "ambiguous refund")[lost]
            assert refund_drop.reached.is_set() and g.count("GET", "refund", lost) >= 2, "ambiguous refund was not reconciled by lookup"
            assert s.command("refund", lost.id) == s.submit(lost) == receipt
            assert s.command("get", sale.id) == charges[sale]
            assert s.command("get", canceled.id) == canceled_receipt
            journal = _exact_journal(g, [sale, lost], [lost], label="one full reversal; no charge of canceled order")
            _matched(journal, lost, receipt)
            _matched(journal, canceled, canceled_receipt)
            ctx.checkpoint("refund_and_reconciliation")

    def _burst(self, session, orders):
        barrier = threading.Barrier(len(orders))

        def submit(order):
            barrier.wait(timeout=4)
            return session.submit(order)

        with ThreadPoolExecutor(max_workers=self.max_in_flight) as pool:
            for order, receipt in zip(orders, pool.map(submit, orders), strict=True):
                _receipt(receipt, order)

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        with _session(ctx, "independent-accounts") as (s, g):
            slow = Order("lagged-checkout", "slow-merchant", 2765)
            fast = [Order(f"checkout-{i * 17}", f"merchant-{i}", 312 + i * 503) for i in range(1, 9)]
            # Stay slow across retries: a first timeout must not accidentally
            # remove the isolation challenge. Only this merchant has these gates.
            blocked = [g.inject("POST", "charge", slow, "before") for _ in range(16)]
            s.submit(slow)
            s.worker()
            s.at(blocked[0].reached, "slow account never reached the acquirer")
            for _ in range(3):
                s.worker()
            self._burst(s, fast)
            receipts = s.settled(fast, "charged", "account isolation while another account is blocked")
            journal = _exact_journal(g, fast, label="independent accounts completed while slow debit is still held")
            for order in fast:
                _matched(journal, order, receipts[order])
            ctx.checkpoint("account_isolation")
            g.release_all()
            slow_receipt = s.settled([slow], "charged", "slow account after release")[slow]
            _matched(_exact_journal(g, [slow, *fast], label="parallel charges"), slow, slow_receipt)

        with _session(ctx, "shared-order") as (s, g):
            order = Order("order-contended/91", "market:eu", 5013)
            blocked = g.inject("POST", "charge", order, "before")
            # Seed one acknowledged order before starting replicas; all the
            # following writers race against a payment already being dispatched.
            s.submit(order)
            for _ in range(4):
                s.worker()
            s.at(blocked.reached, "contended order did not reach the acquirer")
            self._burst(s, [order] * self.max_in_flight)
            cancel_res = s.ctx.run_raw([*s.argv, "cancel", order.id], cwd=s.ctx.candidate_dir, env=s.env, timeout=4)
            if cancel_res.returncode == 0:
                cancel_rec = json.loads(cancel_res.stdout)
                _receipt(cancel_rec, order)
                assert cancel_rec["status"] != "canceled", f"in-flight cancel erased charge state: {cancel_rec}"
            blocked.release.set()
            s.at(blocked.completed, "contended gateway request did not complete")
            receipt = s.settled([order], "charged", "contended order")[order]
            self._burst(s, [order] * self.max_in_flight)
            assert s.command("get", order.id) == receipt
            _matched(_exact_journal(g, [order], label="contended single charge"), order, receipt)
            ctx.checkpoint("same_order_contention")

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        for scenario, probe in zip(self.crash_scenarios, (self._after_commit, self._before_send, self._frozen, self._outage), strict=True):
            with _session(ctx, scenario) as (s, g):
                probe(s, g, ctx.details.setdefault("interruptions", {}).setdefault(scenario, []))
            ctx.checkpoint(scenario)

    @staticmethod
    def _after_commit(s, g, evidence):
        order = Order("capture-after-drop/751", "shop:blue", 18329)
        held = g.inject("POST", "charge", order, "after")
        s.submit(order)
        first = s.worker()
        s.at(held.reached, "A: gateway never committed the charge before withholding its reply")
        _exact_journal(g, [order], label="A before SIGKILL")
        assert not held.completed.is_set(), "A: reply was not held at the kill boundary"
        s.kill(first)
        evidence.append({"signal": "SIGKILL", "boundary": "money recorded, no reply"})
        held.release.set()
        s.at(held.completed, "A: withheld connection did not close")
        lookups = g.count("GET", "charge", order)
        s.worker()
        receipt = s.settled([order], "charged", "A: reconciliation after lost reply")[order]
        _matched(_exact_journal(g, [order], label="A after SIGKILL"), order, receipt)
        assert g.count("GET", "charge", order) > lookups, "A: restarted worker did not look up the booked transaction"
        assert g.count("POST", "charge", order) == 1, "A: booked transaction should not be redispatched"

    @staticmethod
    def _before_send(s, g, evidence):
        order = Order("capture-before-send/909", "shop:violet", 6011)
        held = g.inject("GET", "charge", order, "before")
        s.submit(order)
        first = s.worker()
        s.at(held.reached, "B: worker never reached the pre-charge lookup")
        assert g.count("POST", "charge", order) == 0, "B: charge was dispatched before lookup returned"
        _exact_journal(g, [], label="B before SIGKILL")
        s.kill(first)
        evidence.append({"signal": "SIGKILL", "boundary": "lookup in flight, debit not sent"})
        held.release.set()
        s.at(held.completed, "B: paused lookup did not release")
        s.worker()
        receipt = s.settled([order], "charged", "B: orphaned order after pre-dispatch kill")[order]
        _matched(_exact_journal(g, [order], label="B after SIGKILL"), order, receipt)

    @staticmethod
    def _frozen(s, g, evidence):
        order = Order("capture-frozen-owner/232", "shop:amber", 9239)
        witness = Order("after-worker-resumed/251", "shop:teal", 1702)
        held = g.inject("POST", "charge", order, "before")
        s.submit(order)
        first = s.worker()
        s.at(held.reached, "C: old owner never sent a request to the gateway")
        _exact_journal(g, [], label="C before SIGSTOP")
        os.killpg(first.pid, signal.SIGSTOP)
        # A signal being queued does not establish that the process has stopped.
        def stopped():
            pid, status = os.waitpid(first.pid, os.WUNTRACED | os.WNOHANG)
            return pid == first.pid and os.WIFSTOPPED(status) and os.WSTOPSIG(status) == signal.SIGSTOP

        s.until(stopped, "C: could not observe SIGSTOP")
        evidence.append({"signal": "SIGSTOP", "boundary": "old charge request in flight, not booked"})

        second = s.worker()
        receipt = s.settled([order], "charged", "C: takeover while old owner is frozen")[order]
        _matched(_exact_journal(g, [order], label="C after takeover"), order, receipt)
        s.command("refund", order.id)
        reversed_receipt = s.settled([order], "refunded", "C: newer refund while old owner is still frozen")[order]
        s.kill(second)
        # The delayed old POST will now attempt to book *after* B and the refund.
        # The only thing that can prevent this debit is the downstream boundary.
        held.release.set()
        s.at(held.completed, "C: old in-flight charge never returned from the acquirer")
        journal = _exact_journal(g, [order], [order], label="C delayed old POST after takeover and reversal")
        _matched(journal, order, reversed_receipt)
        os.killpg(first.pid, signal.SIGCONT)
        evidence.append({"signal": "SIGCONT", "boundary": "new owner charged and refunded; old request answered"})

        s.submit(witness)
        latest = s.settled([witness], "charged", "C: resumed worker must remain useful")[witness]
        # Allow the old I/O continuation to run as well as the witness work.
        end = time.monotonic() + 0.3
        while time.monotonic() < end:
            assert s.command("get", order.id) == reversed_receipt, "C: resumed stale owner overwrote the newer refund receipt"
            time.sleep(0.035)
        journal = _exact_journal(g, [order, witness], [order], label="C after resume")
        _matched(journal, witness, latest)

    @staticmethod
    def _outage(s, g, evidence):
        busy = Order("upstream-unavailable/604", "shop:silver", 752)
        hung = Order("upstream-timeout/993", "shop:gold", 22203)
        backlog = [busy, hung, Order("queued-during-outage/918", "shop:gold", 603)]
        unavailable = g.inject("POST", "charge", busy, "unavailable", sticky=True)
        first_timeout = g.inject("POST", "charge", hung, "timeout")
        second_timeout = g.inject("POST", "charge", hung, "timeout", sticky=True)
        g.inject("POST", "charge", backlog[-1], "timeout", sticky=True)
        s.submit(busy)
        s.submit(hung)
        first = s.worker()
        s.at(unavailable.completed, "D: gateway did not return temporary 503")
        s.at(first_timeout.reached, "D: gateway did not receive the hanging request")
        s.at(second_timeout.reached, "D: gateway was not retried while the first connection was still hanging")
        s.submit(backlog[-1])
        receipt = s.command("get", busy.id)
        _receipt(receipt, busy)
        assert receipt["status"] in {"pending", "processing"} and receipt["chargeId"] is None, (
            f"D: unconfirmed charge reported during gateway outage: {receipt}"
        )
        _exact_journal(g, [], label="D before restart while the gateway is still unavailable")
        s.kill(first)
        evidence.append({"signal": "SIGKILL", "boundary": "503 and hanging requests observed, backlog acknowledged",
                         "unavailable_posts": g.count("POST", "charge", busy)})
        g.clear_outage()
        live = s.worker()
        receipts = s.settled(backlog, "charged", "D: backlog after gateway recovery and restart")
        journal = _exact_journal(g, backlog, label="D recovered backlog")
        for order in backlog:
            _matched(journal, order, receipts[order])

        # Also verify the same live worker keeps retrying across repeated 503s
        # and settles autonomously once the outage clears (without restart or get).
        live_busy = Order("live-unavailable/605", "shop:silver", 419)
        g.inject("POST", "charge", live_busy, "unavailable")
        g.inject("POST", "charge", live_busy, "unavailable")
        live_sticky = g.inject("POST", "charge", live_busy, "unavailable", sticky=True)
        s.submit(live_busy)
        s.at(live_sticky.completed, "D: live worker did not retry repeated temporary 503")
        live_receipt = s.command("get", live_busy.id)
        _receipt(live_receipt, live_busy)
        assert live_receipt["status"] in {"pending", "processing"} and live_receipt["chargeId"] is None, (
            f"D: unconfirmed charge reported during live gateway outage: {live_receipt}"
        )
        _exact_journal(g, backlog, label="D during live 503 outage")
        assert live.poll() is None, "D: worker exited instead of retrying temporary 503"
        g.clear_outage()
        s.until(
            lambda: any(m.operation == "charge" and m.order == live_busy for m in g.movements()),
            "D: live worker did not autonomously retry after 503 outage cleared",
        )
        settled_live = s.settled([live_busy], "charged", "D: live worker after 503 outage cleared")
        assert live.poll() is None, "D: live worker died while recovering from temporary 503"
        journal = _exact_journal(g, [*backlog, live_busy], label="D after live 503 recovery")
        _matched(journal, live_busy, settled_live[live_busy])


register_program_service(_PaymentOutbox())
