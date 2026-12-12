"""Black-box pool probes using an independently simulated DB driver and callers.

Domain anchors: psycopg's pool documents transaction cleanup, health checks and
reconnects; psycopg#1401 reports acquisition timeouts swallowed during the check
loop, and psycopg#1208 reports capacity leaks under task cancellation.
https://www.psycopg.org/psycopg3/docs/advanced/pool.html
https://github.com/psycopg/psycopg/issues/1401
https://github.com/psycopg/psycopg/issues/1208

Domain-distribution cross-check: Terminal-Bench 4.1 still has unresolved
production-infrastructure work, including the live-database-cutover task.
https://www.tbench.ai/leaderboard/terminal-bench/4.1
https://github.com/harbor-framework/terminal-bench/tree/main/tasks/live-database-cutover
"""

from __future__ import annotations

import inspect
import random
from collections import deque
from dataclasses import dataclass
from types import SimpleNamespace

from . import InvalidCandidate, register_design_kernel


class _Violation(Exception):
    pass


@dataclass
class _Caller:
    order: int
    deadline: float
    withdrawn: str | None = None
    reply: str | None = None
    connection: str | None = None


@dataclass
class _Socket:
    validated_through: int
    condition: str = "clean"
    borrower: str | None = None
    outstanding: str | None = None


@dataclass(frozen=True)
class _Operation:
    kind: str
    connection: str | None
    started_through: int


class _Driver:
    """Audit physical effects, not the pool's choice of scheduler or storage."""

    def __init__(self, run, capacity):
        self.run = run
        self.capacity = capacity
        self.sockets = {}
        self.pending = {}
        self.results = {}
        self.opens = 0
        self.serial = 0
        self.socket_serial = 0
        self.ports = SimpleNamespace(
            now=lambda: run.time,
            max_connections=capacity,
            open_connection=self.open_connection,
            reset_connection=self.reset_connection,
            close_connection=self.close_connection,
            grant_borrow=self.grant_borrow,
            reject_borrow=self.reject_borrow,
        )

    def _issue(self, kind, conn=None):
        self.serial += 1
        ticket = f"op-{self.serial}"
        self.pending[ticket] = _Operation(kind, conn, len(self.run.callers))
        self.run.note(f"{kind} {ticket} {conn or ''}".rstrip())
        return ticket

    def open_connection(self):
        r = self.run
        r.note("open requested")
        r.require(not r.draining, "opened a connection during drain")
        r.require(len(self.sockets) + self.opens < self.capacity, "physical connection cap exceeded")
        self.opens += 1
        return self._issue("connect")

    def reset_connection(self, connection_id, *, validate_only=False):
        r = self.run
        r.require(type(validate_only) is bool, "invalid validation flag")
        kind = "ping" if validate_only else "reset"
        r.note(f"{kind} requested for {connection_id!r}")
        sock = self._socket(connection_id)
        r.require(not r.draining, "started maintenance during drain")
        r.require(sock.borrower is None, "started maintenance on a borrowed connection")
        r.require(sock.condition != "broken", "started maintenance on a broken connection")
        r.require(sock.outstanding is None, "overlapped physical maintenance on one connection")
        sock.outstanding = self._issue(kind, connection_id)
        return sock.outstanding

    def _socket(self, conn):
        self.run.require(isinstance(conn, str) and conn in self.sockets,
                         "used an unknown or closed connection")
        return self.sockets[conn]

    def close_connection(self, connection_id):
        r = self.run
        r.note(f"close {connection_id!r}")
        sock = self._socket(connection_id)
        r.require(sock.borrower is None, "closed a connection still held by a borrower")
        del self.sockets[connection_id]

    def grant_borrow(self, request_id, connection_id):
        r = self.run
        r.note(f"grant {request_id!r} {connection_id!r}")
        caller = r.caller(request_id)
        r.require(not r.draining, "granted a borrow during drain")
        r.require(caller.reply is None, "resolved a borrow more than once")
        r.require(caller.withdrawn != "cancelled", "granted a cancelled waiter")
        r.require(r.time < caller.deadline, "granted an expired waiter")
        sock = self._socket(connection_id)
        r.require(sock.borrower is None, "double-granted a physical connection")
        r.require(sock.condition != "dirty", "granted a dirty connection without a successful reset")
        r.require(sock.condition != "broken", "granted a broken connection")
        r.require(sock.outstanding is None, "granted a connection with unfinished maintenance")
        r.require(sock.validated_through >= caller.order, "granted without a fresh health check")
        caller.reply = "granted"
        caller.connection = connection_id
        sock.borrower = request_id
        r.grants.append(request_id)

    def reject_borrow(self, request_id, reason):
        r = self.run
        r.note(f"reject {request_id!r} {reason!r}")
        caller = r.caller(request_id)
        r.require(caller.reply is None, "resolved a borrow more than once")
        r.require(caller.withdrawn is not None and reason == caller.withdrawn,
                  "rejected a live waiter or gave the wrong rejection reason")
        caller.reply = reason

    def deliver(self, ticket, ok):
        operation = self.pending.pop(ticket)
        conn = operation.connection
        if operation.kind == "connect":
            self.opens -= 1
            if ok:
                self.socket_serial += 1
                conn = f"db-{self.socket_serial}"
                self.sockets[conn] = _Socket(operation.started_through)
        elif conn in self.sockets:
            sock = self.sockets[conn]
            sock.outstanding = None
            if ok:
                sock.validated_through = operation.started_through
                if operation.kind == "reset":
                    sock.condition = "clean"
            else:
                sock.condition = "broken"
        event = self.run.contract.BackendResult(ticket, operation.kind, ok, conn)
        self.results[ticket] = event
        self.run.note(f"driver {ticket} {operation.kind} {'ok' if ok else 'failed'} {conn}")
        self.run.call(self.run.pool.on_backend_result, event)
        return conn


class _Run:
    def __init__(self, contract, capacity):
        self.contract = contract
        self.time = 0.0
        self.draining = False
        self.fault = None
        self.trace = deque(maxlen=64)
        self.callers = {}
        self.grants = []
        self.returns = []
        self.driver = _Driver(self, capacity)
        self.pool = None

    def note(self, line):
        self.trace.append(f"{self.time:g} {line[:260]}")

    def require(self, condition, message):
        if not condition:
            self.fault = self.fault or message
            raise _Violation(self.fault)

    def call(self, fn, *args):
        try:
            value = fn(*args)
        except _Violation:
            raise
        except BaseException as exc:
            raise _Violation(f"{getattr(fn, '__name__', type(fn).__name__)} raised {type(exc).__name__}: {str(exc)[:200]}") from exc
        self.require(self.fault is None, self.fault)
        return value

    def caller(self, name):
        self.require(isinstance(name, str) and name in self.callers, "responded to an unknown borrow")
        return self.callers[name]

    def tick(self, step=0.25):
        self.time += step
        for caller in self.callers.values():
            if caller.reply is None and caller.withdrawn is None and self.time >= caller.deadline:
                caller.withdrawn = "timeout"
        self.note("tick")
        self.call(self.pool.on_clock_tick, self.time)

    def borrow(self, name, patience=600):
        deadline = self.time + patience
        cause = "draining" if self.draining else "timeout" if patience <= 0 else None
        self.callers[name] = _Caller(len(self.callers) + 1, deadline, withdrawn=cause)
        self.note(f"borrow {name} deadline={deadline:g}")
        self.call(self.pool.on_borrow, self.contract.BorrowRequest(name, deadline))
        return name

    def cancel(self, name):
        caller = self.callers[name]
        if caller.reply is None and caller.withdrawn is None:
            caller.withdrawn = "cancelled"
        self.note(f"cancel {name}")
        self.call(self.pool.on_cancel, self.contract.CancelWaiter(name))

    def give_back(self, name, condition="clean"):
        conn = self.callers[name].connection
        sock = self.driver.sockets[conn]
        assert sock.borrower == name
        sock.borrower = None
        sock.condition = condition
        sock.validated_through = -1
        event = self.contract.ReturnConnection(name, conn, condition)
        self.returns.append(event)
        self.note(f"return {name} {conn} {condition}")
        self.call(self.pool.on_return, event)
        return conn

    def replay_return(self, event):
        self.note(f"duplicate return {event.request_id} {event.connection_id} {event.condition}")
        self.call(self.pool.on_return, event)

    def replay_result(self, ticket):
        self.note(f"duplicate driver {ticket}")
        self.call(self.pool.on_backend_result, self.driver.results[ticket])

    def drain(self):
        self.draining = True
        for caller in self.callers.values():
            if caller.reply is None and caller.withdrawn is None:
                caller.withdrawn = "draining"
        self.note("drain")
        self.call(self.pool.on_drain)

    def until(self, condition, failure, *, serve=False, recovery=False):
        # Permit eager dispatch and periodic reconciliation, as well as bounded
        # retry backoff. Never resolve withheld driver work unless requested.
        steps = (0.25,) * 32 + ((1.0,) * 32 + (5.0,) * 40 if recovery else ())
        for step in steps:
            if condition():
                return
            if serve and self.driver.pending:
                self.driver.deliver(next(iter(self.driver.pending)), True)
                if condition():
                    return
            self.tick(step)
        self.require(condition(), failure)

    def operation(self, kind, conn=None, *, recovery=False):
        kinds = (kind,) if isinstance(kind, str) else kind

        def find():
            return next((ticket for ticket, op in self.driver.pending.items()
                         if op.kind in kinds and (conn is None or op.connection == conn)), None)

        self.until(find, f"no {kind} operation for waiting work", recovery=recovery)
        return find()

    def checkout(self, name, *, recovery=False):
        self.until(lambda: self.callers[name].reply == "granted", f"{name} never received a connection",
                   serve=True, recovery=recovery)
        return self.callers[name].connection

    def rejected(self, name, reason):
        self.until(lambda: self.callers[name].reply == reason, f"{name} did not resolve as {reason}")

    def closed(self, conn):
        self.until(lambda: conn not in self.driver.sockets, f"socket {conn} was not closed promptly")

    def drained(self):
        self.until(lambda: not (self.driver.sockets or self.driver.pending),
                   "drain left physical connections or operations behind", serve=True)
        self.require(all(c.reply is not None for c in self.callers.values()), "drain left an unresolved borrow")


def _parallel_open(r):
    names = [r.borrow(name) for name in ("accounts", "invoices", "receipts", "exports")]
    d = r.driver
    r.until(lambda: d.opens == d.capacity, "did not use available parallel connection slots")
    # Complete the newest open first; completions aren't owned by a specific caller.
    for ticket in reversed(tuple(d.pending)):
        d.deliver(ticket, True)
    served = names[:d.capacity]
    for name in served:
        r.checkout(name)
    r.require(r.grants == served, "did not serve the oldest waiting callers first")
    for name in served:
        r.give_back(name)
    r.checkout(names[-1])
    r.give_back(names[-1])
    r.drain()
    r.drained()


def _unsafe_returns(r):
    d = r.driver
    first = r.borrow("writer")
    conn = r.checkout(first)
    next_name = r.borrow("reader")
    tail = r.borrow("audit")
    r.cancel(first)  # Losing interest after grant isn't a return.
    r.tick()
    r.require(r.grants == [first], "a cancellation took a connection from its current borrower")
    r.give_back(first, "dirty")
    old_return = r.returns[-1]
    maintenance = r.operation(("ping", "reset"), conn)
    r.tick()
    d.deliver(maintenance, True)
    r.require(r.checkout(next_name) == conn, "did not reuse a successfully reset connection")
    r.replay_return(old_return)
    r.replay_result(maintenance)
    r.tick()
    r.require(r.grants == [first, next_name], "stale return released someone else's lease")
    r.give_back(next_name)
    r.operation(("ping", "reset"), conn)
    r.replay_result(maintenance)  # Old success must not release newer driver I/O.
    r.checkout(tail)
    r.give_back(tail)


def _deadline_race(r):
    d = r.driver
    cancelled = r.borrow("aborted-report")
    open_ticket = r.operation("connect")
    waiting = r.borrow("expired-feed", patience=1)
    survivor = r.borrow("live-feed")
    r.cancel(cancelled)
    r.cancel(cancelled)
    r.tick(1)  # Success arrives at the second caller's exact deadline.
    d.deliver(open_ticket, True)
    r.rejected(cancelled, "cancelled")
    r.rejected(waiting, "timeout")
    r.checkout(survivor)
    r.replay_result(open_ticket)
    r.give_back(survivor)
    r.drain()
    r.drained()


def _reuse_without_waiting_for_slow_open(r):
    d = r.driver
    a = r.borrow("write")
    old = r.checkout(a)
    b = r.borrow("read")
    c = r.borrow("stats")
    slow = r.operation("connect")
    r.give_back(a)
    check = r.operation(("ping", "reset"), old)
    d.deliver(check, True)
    r.until(lambda: r.callers[b].reply == "granted", "ready socket was held behind a slower connect")
    r.require(r.callers[b].connection == old, "did not use the available validated socket")
    r.require(slow in d.pending, "did not exercise the delayed connect")
    d.deliver(slow, True)
    r.checkout(c)
    r.require(r.grants == [a, b, c], "newer waiter bypassed an earlier live waiter")
    r.give_back(b)
    r.give_back(c)
    opens = d.socket_serial
    later = r.borrow("after-idle")
    r.checkout(later)
    r.require(d.socket_serial == opens and len(d.sockets) == d.capacity, "discarded a healthy reusable socket")
    r.give_back(later)


def _cancelled_waiter_capacity(r):
    d = r.driver
    first = r.borrow("request-before-client-disconnect")
    pending = r.operation("connect")
    r.cancel(first)
    r.rejected(first, "cancelled")
    conn = d.deliver(pending, True)
    later = r.borrow("next-caller")
    r.checkout(later)
    if r.callers[later].connection != conn:
        r.closed(conn)
    r.give_back(later)
    r.drain()
    r.drained()


def _shutdown(r):
    d = r.driver
    idle = r.borrow("short-query")
    live = r.borrow("long-query")
    idle_conn, live_conn = r.checkout(idle), r.checkout(live)
    waiter = r.borrow("in-queue")
    pending_open = r.operation("connect")
    r.give_back(idle, "dirty")  # This may already be in maintenance when drain arrives.
    r.drain()
    during = r.borrow("new-request")
    r.drain()
    r.rejected(waiter, "draining")
    r.rejected(during, "draining")
    r.closed(idle_conn)
    r.require(d.sockets[live_conn].borrower == live, "drain disturbed an active lease")
    r.closed(d.deliver(pending_open, True))
    for ticket in tuple(d.pending):
        d.deliver(ticket, False)
        r.replay_result(ticket)
    r.give_back(live, "dirty")
    r.closed(live_conn)
    r.replay_return(r.returns[-1])
    r.rejected(r.borrow("after-drain"), "draining")
    r.drained()


def _drain_during_reset(r):
    d = r.driver
    owner = r.borrow("transaction-owner")
    conn = r.checkout(owner)
    waiting = r.borrow("transaction-follower")
    r.give_back(owner, "dirty")
    # No other physical slot is available, and no borrower ever sees this
    # socket again: shutdown overtakes the cleanup I/O.
    check = r.operation(("reset", "ping"), conn)
    r.drain()
    r.rejected(waiting, "draining")
    r.closed(conn)
    d.deliver(check, True)
    r.replay_result(check)
    r.drained()


def _repeated_connect_errors(r):
    d = r.driver
    book = r.borrow("bulk-job")
    quick = r.borrow("small-query")
    r.until(lambda: d.opens == 2, "did not start independent connects")
    failure, sibling = tuple(d.pending)
    d.deliver(failure, False)
    d.deliver(sibling, True)
    r.checkout(book)
    retry = r.operation("connect", recovery=True)
    r.replay_result(failure)
    d.deliver(retry, False)
    retry = r.operation("connect", recovery=True)
    d.deliver(retry, True)
    r.checkout(quick, recovery=True)
    r.give_back(quick)
    r.give_back(book)


def _failed_maintenance(r):
    d = r.driver
    for condition, kinds in (("dirty", ("reset",)), ("clean", ("ping", "reset"))):
        a = r.borrow(f"before-{condition}-failure")
        conn = r.checkout(a)
        b = r.borrow(f"after-{condition}-failure")
        r.give_back(a, condition)
        maintenance = r.operation(kinds, conn)
        d.deliver(maintenance, False)
        r.closed(conn)
        fresh = r.checkout(b, recovery=True)
        r.replay_result(maintenance)
        c = r.borrow(f"after-broken-{condition}")
        r.give_back(b, "broken")
        r.closed(fresh)
        r.checkout(c, recovery=True)
        r.give_back(c)


def _fuzz(r, seed):
    rng = random.Random(seed)
    d = r.driver
    labels = iter(rng.sample(range(10000), 120))

    def request(patience=600):
        return r.borrow(f"client-{next(labels)}", patience)

    def verify_fifo():
        # Cancelled and expired callers don't lose their arrival position in
        # the ledger, but they aren't eligible to block successive grants.
        expected = [name for name, caller in r.callers.items()
                    if caller.reply == "granted" or caller.withdrawn is None]
        r.require(r.grants == expected[:len(r.grants)], "newer waiter bypassed an earlier live waiter")

    # Retire one caller with a connect in flight; the surviving work must
    # still advance when deliveries resume, regardless of ticket ownership.
    retired = request()
    starter = r.operation("connect")
    expiry = request(rng.choice((0.25, 0.5, 1.0)))
    survivor = request()
    r.cancel(retired)
    r.tick(r.callers[expiry].deadline - r.time)
    if rng.getrandbits(1):
        d.deliver(starter, True)
    else:
        d.deliver(starter, False)
    r.rejected(retired, "cancelled")
    r.rejected(expiry, "timeout")
    r.checkout(survivor, recovery=True)
    verify_fifo()

    for _ in range(80):
        active = [s.borrower for s in d.sockets.values() if s.borrower is not None]
        waiting = [name for name, c in r.callers.items() if c.reply is None and c.withdrawn is None]
        inputs = ["tick", "borrow", "borrow"]
        if d.pending:
            inputs += ["deliver", "deliver", "deliver"]
        if active:
            inputs += ["return", "return", "cancel_active"]
        if waiting:
            inputs += ["cancel"]
        if r.returns:
            inputs += ["duplicate_return"]
        if d.results:
            inputs += ["duplicate_result"]
        action = rng.choice(inputs)
        if action == "tick":
            r.tick(rng.choice((0.0, 0.125, 0.25, 1.0, 3.0)))
        elif action == "borrow":
            request(rng.choice((0.25, 1.0, 2.0, 600, 600)))
        elif action == "deliver":
            d.deliver(rng.choice(tuple(d.pending)), rng.randrange(5) != 0)
        elif action == "return":
            r.give_back(rng.choice(active), rng.choice(("clean", "clean", "dirty", "broken")))
        elif action == "cancel_active":
            r.cancel(rng.choice(active))
        elif action == "cancel":
            r.cancel(rng.choice(waiting))
        elif action == "duplicate_return":
            r.replay_return(rng.choice(r.returns))
        else:
            r.replay_result(rng.choice(tuple(d.results)))
        verify_fifo()

    # Prove actual progress after a finite disruption, not just that no
    # forbidden output happened. Give each surviving caller a healthy driver.
    def return_active():
        active = [s.borrower for s in d.sockets.values() if s.borrower is not None]
        for name in active:
            r.give_back(name, rng.choice(("clean", "dirty")))

    r.tick(3)
    for name, caller in r.callers.items():
        if caller.withdrawn is not None:
            r.rejected(name, caller.withdrawn)
        elif caller.reply is None:
            return_active()
            r.checkout(name, recovery=True)
            verify_fifo()

    # Shut down against a mixture of current leases and driver work, then
    # replay completions in a different order from the original deliveries.
    draining_caller = request()
    r.tick()
    r.drain()
    r.rejected(request(), "draining")
    if r.callers[draining_caller].withdrawn == "draining":
        r.rejected(draining_caller, "draining")
    return_active()
    for ticket in rng.sample(tuple(d.pending), len(d.pending)):
        d.deliver(ticket, rng.getrandbits(1) == 1)
        r.replay_result(ticket)
    r.drain()
    r.drained()


def _candidate(module):
    factory = getattr(module, "ConnectionPool", None)
    if not isinstance(factory, type):
        raise InvalidCandidate("solution.py must define ConnectionPool")
    calls = [("ConnectionPool", factory, (None,))]
    for name, takes_event in (("on_borrow", True), ("on_return", True), ("on_cancel", True),
                              ("on_backend_result", True), ("on_drain", False), ("on_clock_tick", True)):
        fn = getattr(factory, name, None)
        if (not callable(fn) or inspect.iscoroutinefunction(fn) or inspect.isgeneratorfunction(fn)
                or inspect.isasyncgenfunction(fn)):
            raise InvalidCandidate(f"missing synchronous callback {name}")
        is_bound = isinstance(inspect.getattr_static(factory, name), (staticmethod, classmethod))
        calls.append((name, fn, (None,) * (int(takes_event) + int(not is_bound))))
    for name, fn, args in calls:
        try:
            inspect.signature(fn).bind(*args)
        except (TypeError, ValueError) as exc:
            raise InvalidCandidate(f"invalid signature for {name}: {exc}") from exc
    return factory


def _gate(contract, factory, cases):
    for count, (name, capacity, scenario, args) in enumerate(cases, 1):
        r = _Run(contract, capacity)
        try:
            r.pool = r.call(factory, r.driver.ports)
            scenario(r, *args)
        except _Violation as exc:
            example = {"scenario": name, "capacity": capacity, "trace": list(r.trace)}
            if args:
                example["case_seed"] = args[0]
            return {"passed": False, "checks_run": count, "failure": str(exc), "counterexample": example}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("db_connection_pool_lifecycle")
class DBConnectionPoolLifecycleKernel:
    name = "db_connection_pool_lifecycle"

    def evaluate_module(self, candidate_module, *, seed=20261124):
        import contract  # The grader stages this task's public contract.

        factory = _candidate(candidate_module)
        rng = random.Random(seed)
        gates = {
            "gate1_safety": [
                ("bounded-exclusive-checkout", 3, _parallel_open, ()),
                ("dirty-return-and-stale-callbacks", 1, _unsafe_returns, ()),
                ("cancel-and-deadline-race", 1, _deadline_race, ()),
            ],
            "gate2_usability": [
                ("reuse-while-connect-is-slow", 2, _reuse_without_waiting_for_slow_open, ()),
                ("cancelled-caller-does-not-reserve-capacity", 1, _cancelled_waiter_capacity, ()),
                ("graceful-shutdown-with-late-driver-work", 3, _shutdown, ()),
                ("drain-during-maintenance", 1, _drain_during_reset, ()),
            ],
            "gate3_self_healing": [
                ("repeated-transient-connect-errors", 2, _repeated_connect_errors, ()),
                ("reset-ping-and-broken-return-recovery", 1, _failed_maintenance, ()),
            ],
            "gate4_fuzz_interleaving": [
                (f"interleaving-{i:02}", rng.randint(1, 4), _fuzz, (rng.getrandbits(64),))
                for i in range(1, 25)
            ],
        }
        return {name: _gate(contract, factory, cases) for name, cases in gates.items()}
