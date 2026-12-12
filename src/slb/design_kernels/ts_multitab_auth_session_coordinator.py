"""Deterministic external browser + one-use OAuth issuer for the multi-tab kernel."""

from __future__ import annotations

import random
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession

_FUZZ_CASES = 24


class _Violation(AssertionError):
    def __init__(self, reason: str, expected: object, observed: object) -> None:
        super().__init__(reason)
        self.expected = expected
        self.observed = observed


def _require(ok: bool, reason: str, expected: object, observed: object) -> None:
    if not ok:
        raise _Violation(reason, expected, observed)


@dataclass
class _Request:
    family: int | None
    pending: tuple[str, int] | None = None
    accepted: bool = False
    outcome: str | None = None


@dataclass
class _Tab:
    online: bool = True
    running: bool = True
    view: str = "signed_out"
    requests: dict[str, _Request] = field(default_factory=dict)


@dataclass
class _Attempt:
    tab: str
    ticket: str
    operation: str
    credential: str
    family: int
    deadline: int
    result: dict | str | None = None
    delivered: bool = False


class _Browser:
    """Only inspect calls/public views; never inspect the coordinator's stored JSON.

    The issuer can commit before the adapter delivers a result. A lost result
    retires the transport slot at the deadline, not the issuer's commit.
    """

    def __init__(self, session: ProcessSession, seed: int, timeout: int) -> None:
        self.session = session
        self.seed = seed
        self.timeout = timeout
        self.now = 0
        self.sequence = 0
        self.serial = 0
        self.families = 0
        self.family: int | None = None
        self.tabs: dict[str, _Tab] = {}
        self.mail: list[tuple[str, str, object]] = []
        self.events: list[tuple[str, dict]] = []
        self.trace: deque[dict] = deque(maxlen=45)
        self.attempts: list[_Attempt] = []
        self.tickets: set[tuple[str, str]] = set()
        self.access: dict[str, tuple[int, int]] = {}
        self.rejected: set[str] = set()  # observed 401s
        self.denied: set[str] = set()  # issuer rejection, possibly not observed yet
        self.offered: dict[str, int] = {}  # refresh credentials delivered to at least one tab
        self.issuer_tip: dict[int, str] = {}
        self.operations: dict[str, str] = {}
        self.receipts: dict[tuple[str, str], dict] = {}

    def _tokens(self, family: int, ttl: int) -> dict:
        self.serial += 1
        tag = f"{self.seed:x}.{self.serial:x}"
        self.issuer_tip[family] = f"refresh/{tag}"
        return {"access": f"access/{tag}", "refresh": f"refresh/{tag}", "expiresAt": self.now + ttl}

    def _offer(self, family: int, tokens: dict) -> None:
        self.access[tokens["access"]] = (family, tokens["expiresAt"])
        self.offered[tokens["refresh"]] = family

    def _usable(self, token: object) -> bool:
        if not isinstance(token, str) or token not in self.access:
            return False
        family, expires = self.access[token]
        return family == self.family and expires > self.now and token not in self.rejected

    def status(self) -> str:
        return "signed_in" if self.family is not None else "signed_out"

    def _call(self, command: dict) -> list:
        self.trace.append(command)
        try:
            response = self.session.call(command)
        except ProcessKernelError as exc:
            raise _Violation("coordinator raised an error", "successful event handling", str(exc)) from exc
        if response.get("ok") is not True or not isinstance(response.get("calls"), list):
            raise InvalidCandidate("malformed harness response")
        return response["calls"]

    def _observe(self, tab: str, calls: list, *, replay: bool = False) -> None:
        local = self.tabs[tab]
        for call in calls:
            _require(isinstance(call, list) and bool(call), "invalid world effect", "a port call", call)
            kind, *args = call
            if replay:
                _require(kind == "publish" and args == [local.view], "event replay repeated a world effect", [], call)
                continue
            if kind in ("broadcast", "refresh", "api"):
                _require(local.online, "network call from offline tab", "no network effect", call)
            if kind == "publish" and len(args) == 1:
                _require(args[0] == self.status(), "tab published a stale session status", self.status(), call)
                local.view = args[0]
            elif kind == "broadcast" and len(args) == 1:
                self.mail.extend((dst, tab, args[0]) for dst, other in self.tabs.items() if dst != tab and other.online)
            elif kind == "refresh" and len(args) == 3 and all(isinstance(arg, str) for arg in args):
                self._dispatch_refresh(tab, *args)
            elif kind == "api" and len(args) == 2 and isinstance(args[0], str):
                self._api(tab, *args)
            elif kind == "finish" and len(args) == 2 and isinstance(args[0], str):
                self._finish(tab, *args)
            else:
                raise _Violation("invalid world effect", "a contract.ts port call", call)
        if not replay:
            _require(local.view == self.status(), "tab did not converge to browser sign-in status",
                     self.status(), local.view)

    def _dispatch_refresh(self, tab: str, ticket: str, operation: str, credential: str) -> None:
        active = [(a.tab, a.ticket) for a in self.attempts if not a.delivered and self.now < a.deadline]
        _require(not active, "overlapping refresh attempts can revoke a single-use session",
                 "no existing in-flight refresh", {"active": active, "started": [tab, ticket]})
        _require(self.family is not None and self.offered.get(credential) == self.family,
                 "attempted refresh with a retired or unknown family", self.family, credential)
        _require((tab, ticket) not in self.tickets, "refresh ticket was reused", "a fresh ticket", [tab, ticket])
        original = self.operations.setdefault(credential, operation)
        _require(operation == original, "retry used another operation with a single-use refresh token",
                 original, operation)
        self.tickets.add((tab, ticket))
        self.attempts.append(_Attempt(tab, ticket, operation, credential, self.family, self.now + self.timeout))

    def _api(self, tab: str, id: str, access: str) -> None:
        request = self.tabs[tab].requests.get(id)
        _require(request is not None and request.outcome is None and request.pending is None and not request.accepted,
                 "API request was unsolicited or dispatched twice without a 401", "an unsettled ready request", [id, access])
        _require(request.family is not None and request.family == self.family and self._usable(access),
                 "API dispatch used expired, rejected or retired credentials", "usable credentials for this request's family",
                 {"id": id, "access": access, "family": self.family, "request_family": request.family, "now": self.now})
        request.pending = (access, 401 if access in self.denied else 200)

    def _finish(self, tab: str, id: str, outcome: str) -> None:
        request = self.tabs[tab].requests.get(id)
        _require(request is not None and request.outcome is None, "request finished more than once or was never submitted",
                 "one finish per submitted request", [id, outcome])
        expected = ("signed_out" if request.family is None or request.family != self.family
                    else "ok" if request.accepted else None)
        _require(expected is not None and outcome == expected, "request was rejected too early or finished without its reply",
                 expected, [id, outcome])
        request.outcome = outcome

    def open(self, tab: str) -> None:
        assert tab not in self.tabs
        self.tabs[tab] = _Tab()
        self._observe(tab, self._call({"open": tab, "now": self.now, "timeoutMs": self.timeout}))

    def close(self, tab: str) -> None:
        self._call({"close": tab})
        del self.tabs[tab]
        self.mail = [packet for packet in self.mail if packet[0] != tab]

    def event(self, tab: str, kind: str, **fields: object) -> tuple[str, dict]:
        assert self.tabs[tab].running
        self.sequence += 1
        event = {"eid": f"{self.seed:x}/{self.sequence:x}", "kind": kind, **fields}
        data = (tab, event)
        self.events.append(data)
        self._observe(tab, self._call({"tab": tab, "now": self.now, "event": event}))
        return data

    def replay(self, data: tuple[str, dict]) -> None:
        tab, event = data
        self._observe(tab, self._call({"tab": tab, "now": self.now, "event": event}), replay=True)

    def login(self, tab: str, ttl: int = 1000) -> tuple[str, dict]:
        self.families += 1
        self.family = self.families
        tokens = self._tokens(self.family, ttl)
        self._offer(self.family, tokens)
        mark = len(self.mail)
        event = self.event(tab, "login", tokens=tokens)
        self._broadcasted(tab, mark, "login")
        return event

    def logout(self, tab: str) -> tuple[str, dict]:
        was_signed_in = self.family is not None
        self.family = None
        mark = len(self.mail)
        event = self.event(tab, "logout")
        if was_signed_in:
            self._broadcasted(tab, mark, "sign-out")
        return event

    def _broadcasted(self, sender: str, before: int, cause: str) -> None:
        if self.tabs[sender].online and any(tab != sender and other.online for tab, other in self.tabs.items()):
            _require(len(self.mail) > before, f"{cause} was not broadcast to peers", "a broadcast", [])

    def request(self, tab: str, id: str) -> tuple[str, dict]:
        local = self.tabs[tab]
        assert id not in local.requests
        local.requests[id] = _Request(self.family)
        return self.event(tab, "request", id=id)

    def answered(self, tab: str, id: str, status: int | None = None) -> tuple[str, dict]:
        request = self.tabs[tab].requests[id]
        assert request.pending is not None
        access, default = request.pending
        status = default if status is None else status
        request.pending = None
        if status == 200:
            request.accepted = True
        else:
            self.rejected.add(access)
            self.denied.add(access)
        return self.event(tab, "reply", id=id, access=access, status=status)

    def dispatch(self, tab: str, id: str, reason: str) -> tuple[str, int]:
        request = self.tabs[tab].requests[id]
        _require(request.pending is not None, reason, "an API dispatch", request.outcome)
        return request.pending

    def outcome(self, tab: str, id: str, expected: str, reason: str) -> None:
        actual = self.tabs[tab].requests[id].outcome
        _require(actual == expected, reason, expected, actual)

    def latest(self, reason: str, after: int = 0) -> _Attempt:
        _require(len(self.attempts) > after, reason, "a refresh dispatch", len(self.attempts))
        return self.attempts[-1]

    def decide(self, attempt: _Attempt, result: str = "success", *, commit: bool = False, ttl: int = 1000) -> None:
        assert attempt.result is None
        receipt_key = (attempt.credential, attempt.operation)
        if result == "success" or commit:
            if receipt_key not in self.receipts and attempt.family == self.family:
                _require(self.issuer_tip[attempt.family] == attempt.credential,
                         "issuer saw reuse of a consumed refresh token", self.issuer_tip[attempt.family], attempt.credential)
                self.receipts[receipt_key] = self._tokens(attempt.family, ttl)
        attempt.result = (self.receipts.get(receipt_key, "revoked") if result == "success" else result)
        self.trace.append({"issuer": result, "tab": attempt.tab, "ticket": attempt.ticket,
                           "committed": receipt_key in self.receipts})

    def deliver(self, attempt: _Attempt, *, announce: bool = False) -> tuple[str, dict]:
        assert not attempt.delivered and attempt.result is not None
        attempt.delivered = True
        current = attempt.family == self.family
        if isinstance(attempt.result, dict):
            self._offer(attempt.family, attempt.result)
        elif attempt.result == "revoked" and current:
            self.family = None
        mark = len(self.mail)
        event = self.event(attempt.tab, "refreshed", ticket=attempt.ticket, result=attempt.result)
        if current and (announce or attempt.result == "revoked"):
            self._broadcasted(attempt.tab, mark, "rotation" if announce else "revocation")
        return event

    def link(self, tab: str, online: bool) -> None:
        self.tabs[tab].online = online
        self.event(tab, "link", online=online)

    def clock(self, delta: int = 0, *tabs: str) -> None:
        assert delta >= 0
        self.now += delta
        for tab in tabs or tuple(self.tabs):
            if self.tabs[tab].running:
                self.event(tab, "clock")

    def packet(self, packet: tuple[str, str, object]) -> None:
        dst, src, payload = packet
        if dst in self.tabs and self.tabs[dst].online and self.tabs[dst].running:
            self.event(dst, "packet", **{"from": src, "data": payload})

    def flush(self) -> None:
        packets, self.mail = self.mail, []
        for packet in packets:
            self.packet(packet)


def _singleflight(ui: _Browser) -> None:
    for tab in ("west", "east", "south"):
        ui.open(tab)
    ui.login("west")
    ui.flush()
    ui.request("west", "first")
    ui.dispatch("west", "first", "healthy request did not reach the API")
    ui.request("east", "already-out")
    ui.dispatch("east", "already-out", "second healthy request was blocked")
    ui.answered("west", "first", 401)
    ui.latest("observed 401 did not start refresh")
    ui.answered("east", "already-out", 401)
    ui.request("south", "follower")
    ui.clock(ui.timeout - 1)
    first = ui.latest("no in-flight refresh")
    ui.decide(first)
    receipt = ui.deliver(first, announce=True)
    ui.flush()
    ui.replay(receipt)


def _logout_fence(ui: _Browser) -> None:
    ui.open("refreshing")
    ui.open("other")
    login = ui.login("refreshing", ttl=1)
    ui.flush()
    ui.clock(1, "refreshing")
    ui.request("refreshing", "expires")
    a = ui.latest("expiry did not start a refresh")
    ui.decide(a)  # The issuer rotated before logout; its success is still in transit.
    ui.request("other", "waiting")
    logoff = ui.logout("other")
    stale_packets = ui.mail[:]
    ui.mail.clear()  # Nothing tells the refresh leader about this logout in time.
    ui.request("refreshing", "after-logout")
    ui.outcome("refreshing", "after-logout", "signed_out", "signed-out request did not terminate")
    late = ui.deliver(a)
    ui.request("refreshing", "after-late-result")
    ui.outcome("refreshing", "expires", "signed_out", "logout did not settle the refresh waiters")
    ui.outcome("other", "waiting", "signed_out", "logout left a queued request behind")
    ui.replay(login)
    ui.login("other")
    ui.replay(logoff)
    ui.replay(late)
    for packet in stale_packets:
        ui.packet(packet)
    ui.request("refreshing", "new-family")
    ui.dispatch("refreshing", "new-family", "late work fenced out the new family")


def _old_receipt_after_login(ui: _Browser) -> None:
    ui.open("first-tab")
    ui.open("second-tab")
    ui.login("first-tab", ttl=1)
    ui.clock(1, "first-tab")
    ui.request("first-tab", "before")
    old = ui.latest("expiry did not start refresh")
    ui.decide(old)
    ui.logout("second-tab")
    ui.login("second-tab")
    ui.link("first-tab", False)
    ui.request("first-tab", "after")
    ui.deliver(old)  # A first delivery, not a replay; this tab is still offline.
    ui.link("first-tab", True)
    ui.outcome("first-tab", "before", "signed_out", "the new login adopted the old family's request")
    ui.dispatch("first-tab", "after", "old receipt interfered with reconnect into the new login")
    ui.answered("first-tab", "after")
    ui.outcome("first-tab", "after", "ok", "new family request failed after the retired receipt")


def _revocation_fence(ui: _Browser) -> None:
    ui.open("one")
    ui.open("two")
    ui.login("one")
    ui.request("two", "pre-401-api")
    ui.dispatch("two", "pre-401-api", "healthy request did not start")
    ui.request("one", "gets-401")
    ui.dispatch("one", "gets-401", "healthy request did not start")
    ui.answered("one", "gets-401", 401)
    a = ui.latest("401 did not start refresh")
    ui.link("two", False)
    ui.request("two", "offline-queued")
    ui.decide(a, "revoked")
    ui.deliver(a)
    ui.answered("two", "pre-401-api", 200)
    ui.link("two", True)
    for id in ("offline-queued", "pre-401-api"):
        ui.outcome("two", id, "signed_out", "revocation left an old request live after reconnect")
    ui.outcome("one", "gets-401", "signed_out", "revocation did not settle the triggering request")


def _queued_requests(ui: _Browser) -> None:
    for tab in ("red", "green", "blue"):
        ui.open(tab)
    ui.login("red", ttl=4)
    ui.flush()
    ui.request("red", "normal")
    ui.dispatch("red", "normal", "healthy request was blocked")
    ui.answered("red", "normal")
    ui.outcome("red", "normal", "ok", "healthy API response did not finish")
    ui.request("blue", "old-api")
    ui.dispatch("blue", "old-api", "healthy request was blocked")
    ui.link("blue", False)
    ui.clock(4)
    ids = [("red", "expiry"), ("green", "queue/1"), ("green", "queue/2"), ("blue", "offline")]
    for tab, id in ids:
        ui.request(tab, id)
    a = ui.latest("expired credentials did not start a refresh")
    ui.decide(a)
    ui.deliver(a, announce=True)
    ui.flush()
    ui.link("blue", True)
    late_401 = ui.answered("blue", "old-api", 401)
    ids.append(("blue", "old-api"))
    for tab, id in ids:
        ui.dispatch(tab, id, "queued request did not resume with the rotated token")
        reply = ui.answered(tab, id)
        ui.outcome(tab, id, "ok", "resumed request did not finish")
        ui.replay(reply)
    ui.replay(late_401)


def _relogin(ui: _Browser) -> None:
    ui.open("login-tab")
    ui.open("worker")
    ui.login("login-tab", ttl=1)
    ui.clock(1, "login-tab")
    ui.request("login-tab", "expired")
    retired = ui.latest("expired session did not refresh")
    ui.decide(retired, "revoked")
    ui.logout("worker")
    ui.login("worker", ttl=3)
    ui.mail.clear()
    ui.request("login-tab", "new")
    ui.dispatch("login-tab", "new", "request could not use a new login while an old refresh was in flight")
    ui.answered("login-tab", "new")
    ui.outcome("login-tab", "new", "ok", "new login did not restore normal API access")
    ui.clock(3)
    ui.request("worker", "requires-refresh")
    ui.deliver(retired)  # Old family's revocation can release transport, not the new session.
    ui.clock(0)
    fresh = ui.latest("new session did not refresh after retired family's callback", after=1)
    ui.decide(fresh)
    ui.deliver(fresh, announce=True)
    ui.flush()
    ui.dispatch("worker", "requires-refresh", "new family's queued request was lost")


def _takeover(ui: _Browser, disruption: str) -> None:
    for tab in ("lead", "survivor", "latecomer"):
        ui.open(tab)
    ui.login("lead", ttl=2)
    ui.clock(2, "lead")
    ui.request("lead", "initiator")
    leader = ui.latest("leader never started refresh")
    # Ambiguous failure: the issuer spent the credential, but the only
    # callback may never arrive. A different operation would reuse it.
    ui.decide(leader, commit=True)
    if disruption == "closed":
        ui.close(leader.tab)
    elif disruption == "frozen":
        ui.tabs[leader.tab].running = False
    else:
        ui.link(leader.tab, False)
    ui.mail.clear()
    ui.request("survivor", "still-here")
    for _ in range(3):
        ui.clock(ui.timeout, "survivor", "latecomer")
        if len(ui.attempts) > 1:
            break
    recovery = ui.latest("online tab did not take over the abandoned refresh", after=1)
    _require(recovery.tab != leader.tab, "unavailable tab tried to take over", "a surviving tab", recovery.tab)
    ui.decide(recovery)
    ui.deliver(recovery, announce=True)
    ui.mail.clear()  # poll/reconnect must work even after dropping the rotation broadcast
    ui.clock(0, "survivor", "latecomer")
    ui.dispatch("survivor", "still-here", "takeover did not restore queued API traffic")
    ui.answered("survivor", "still-here")
    ui.outcome("survivor", "still-here", "ok", "recovered API call did not complete")
    if disruption != "closed":
        if disruption == "frozen":
            ui.tabs[leader.tab].running = True
            ui.clock(0, leader.tab)
        else:
            ui.link(leader.tab, True)
        ui.deliver(leader)  # Out-of-order success for a superseded attempt.
        ui.dispatch(leader.tab, "initiator", "original tab did not converge when it resumed")
    else:
        ui.open("reopened")
        ui.request("reopened", "new-tab")
        ui.dispatch("reopened", "new-tab", "new tab did not see the recovered session")


def _ambiguous_retry(ui: _Browser) -> None:
    ui.open("alpha")
    ui.open("beta")
    ui.login("alpha", ttl=1)
    ui.clock(1)
    ui.request("alpha", "wait")
    a = ui.latest("refresh did not start")
    ui.decide(a, "retry", commit=True)
    retry_event = ui.deliver(a)
    ui.replay(retry_event)
    for _ in range(3):
        if len(ui.attempts) > 1:
            break
        ui.clock(ui.timeout)
    recovered = ui.latest("transient failure did not recover", after=1)
    ui.decide(recovered)
    ui.deliver(recovered, announce=True)
    ui.flush()
    ui.dispatch("alpha", "wait", "ambiguous refresh failure stranded a request")


def _interleaving(ui: _Browser) -> None:
    rng = random.Random(ui.seed)
    for tab in ("tab-0", "tab-1", "tab-2"):
        ui.open(tab)
    ui.login("tab-0", ttl=rng.randint(3, 12))
    for tab in ui.tabs:
        ui.request(tab, "initial")
        ui.dispatch(tab, "initial", "healthy request was blocked during startup")
    ui.answered(rng.choice(list(ui.tabs)), "initial", 401)

    for n in range(72):
        running = [tab for tab, local in ui.tabs.items() if local.running]
        online = [tab for tab in running if ui.tabs[tab].online]
        callbacks = [a for a in ui.attempts if a.tab in online and a.result is not None and not a.delivered]
        undecided = [a for a in ui.attempts if a.result is None]
        replies = [(tab, id) for tab in running for id, req in ui.tabs[tab].requests.items() if req.pending]
        action = rng.randrange(24)
        if action < 5:
            ui.request(rng.choice(running), f"request-{n}")
        elif action < 8 and replies:
            tab, id = rng.choice(replies)
            ui.answered(tab, id, 401 if rng.randrange(5) == 0 else None)
        elif action < 11 and (undecided or callbacks):
            if callbacks and (not undecided or rng.randrange(2)):
                ui.deliver(rng.choice(callbacks))
            else:
                result = rng.choices(["success", "retry", "revoked"], [7, 3, 1])[0]
                ui.decide(rng.choice(undecided), result, commit=result == "retry" and rng.choice([True, False]),
                          ttl=rng.randint(4, 28))
        elif action == 11 and online:
            ui.logout(rng.choice(online))
        elif action == 12 and online:
            ui.login(rng.choice(online), ttl=rng.randint(4, 23))
        elif action == 13:
            tab = rng.choice(running)
            if not ui.tabs[tab].online or len(online) > 1:
                ui.link(tab, not ui.tabs[tab].online)
        elif action == 14 and len(online) > 1:
            tab = rng.choice([a.tab for a in callbacks] + online)
            if rng.randrange(2):
                ui.tabs[tab].running = False
            else:
                ui.close(tab)
        elif action == 15:
            frozen = [tab for tab, local in ui.tabs.items() if not local.running]
            if frozen and rng.randrange(2):
                tab = rng.choice(frozen)
                ui.tabs[tab].running = True
                ui.clock(0, tab)
            elif len(ui.tabs) < 5:
                ui.open(f"new-{n}")
        elif action < 19 and ui.mail:
            packet = ui.mail.pop(rng.randrange(len(ui.mail)))
            if rng.randrange(4):
                ui.packet(packet)
                if rng.randrange(3) == 0:
                    ui.packet(packet)
        elif action == 19:
            ui.replay(rng.choice([event for event in ui.events if event[0] in running]))
        else:
            rng.shuffle(running)
            ui.clock(rng.randrange(0, ui.timeout + 2), *running[:rng.randint(1, len(running))])

    # With the faults removed, every live tab must converge and every request
    # must settle. Bounding this phase also rejects coordinators that only
    # look safe because they stop making progress.
    for tab, local in ui.tabs.items():
        local.running = True
        if not local.online:
            ui.link(tab, True)
    for _ in range(2 * ui.timeout + 8):
        for attempt in reversed(ui.attempts[:]):
            if attempt.tab in ui.tabs and not attempt.delivered:
                if attempt.result is None:
                    ui.decide(attempt)
                ui.deliver(attempt)
        ui.flush()
        for tab, local in ui.tabs.items():
            for id, req in local.requests.items():
                if req.pending is not None:
                    ui.answered(tab, id)
        waiting = [(tab, id) for tab, local in ui.tabs.items()
                   for id, req in local.requests.items() if req.outcome is None]
        if not waiting:
            break
        ui.clock(1)
    _require(not waiting, "requests did not settle after connectivity recovered", [], waiting)


_Case = Callable[[_Browser], None]


def _run_gate(stage: Path, cases: list[tuple[str, int, int, _Case]]) -> dict:
    result = {"passed": True, "checks_run": 0, "failure": None, "counterexample": None}
    for scenario, seed, timeout, case in cases:
        with ProcessSession(["node", "harness.ts"], cwd=stage) as session:
            ui = _Browser(session, seed, timeout)
            result["checks_run"] += 1
            try:
                case(ui)
            except _Violation as exc:
                if result["passed"]:
                    result.update(passed=False, failure=str(exc), counterexample={
                        "scenario": scenario, "case_seed": seed, "trace": list(ui.trace),
                        "expected": exc.expected, "observed": exc.observed,
                    })
    return result


@register_design_kernel("ts_multitab_auth_session_coordinator")
class TsMultitabAuthSessionCoordinator:
    name = "ts_multitab_auth_session_coordinator"

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        if not (stage / "harness.ts").is_file():
            raise FileNotFoundError("missing staged harness.ts")
        seeds = random.Random(seed).sample(range(1 << 32), _FUZZ_CASES)
        return {
            "gate1_safety": _run_gate(stage, [
                ("single-use-rotation", 11, 13, _singleflight),
                ("logout-fence", 12, 11, _logout_fence),
                ("revocation-fence", 13, 17, _revocation_fence),
                ("receipt-after-login", 14, 15, _old_receipt_after_login),
            ]),
            "gate2_usability": _run_gate(stage, [
                ("queued-requests", 21, 9, _queued_requests),
                ("new-login", 22, 15, _relogin),
            ]),
            "gate3_self_healing": _run_gate(stage, [
                ("closed-leader", 31, 10, lambda ui: _takeover(ui, "closed")),
                ("frozen-leader", 32, 13, lambda ui: _takeover(ui, "frozen")),
                ("offline-leader", 33, 8, lambda ui: _takeover(ui, "offline")),
                ("ambiguous-retry", 34, 11, _ambiguous_retry),
            ]),
            "gate4_fuzz_interleaving": _run_gate(stage, [
                ("interleaved-browser-traffic", s, 8 + s % 12, _interleaving) for s in seeds
            ]),
        }
