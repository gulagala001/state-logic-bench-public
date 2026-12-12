"""Black-box probes of edge reads, origin attempts, and exact-key purges.

Real-world anchors: Pocket #37 reports resurrection of an old fill after a
successful purge; Varnish #4082 covers invalidation racing revalidation. The
stale serving window is the operational trade-off described in RFC 5861.
https://github.com/doeixd/pocket/issues/37
https://github.com/varnishcache/varnish-cache/pull/4082
https://www.rfc-editor.org/rfc/rfc5861.html#section-3

Sourcing check: the live Terminal-Bench 4.1 leaderboard showed 71.2% at
the top. Its operational software tasks informed the domain comparison; the
edge-cache incidents above motivate this mechanism (https://www.tbench.ai/leaderboard).
"""

from __future__ import annotations

import inspect
import random
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace

from . import InvalidCandidate, register_design_kernel


class _Violation(Exception):
    pass


def _require(condition, message):
    if not condition:
        raise _Violation(message)


@dataclass
class _Fetch:
    key: str
    deadline: float
    body: str
    retired: bool = False


@dataclass(frozen=True)
class _Receipt:
    body: str
    expires: float


class _Edge:
    """Physical ledger, not a cache algorithm. It never chooses who should wait or retry."""

    def __init__(self, contract, timeout):
        self.contract = contract
        self.timeout = timeout
        self.time = 0.0
        self.trace = deque(maxlen=64)
        self.fault = None
        self.manager = None
        self.requests = {}
        self.replies = {}
        self.fetches = {}
        self.live = {}  # key -> eligible physical attempt; retired transport may still report
        self.receipts = {}
        self.delivering = None  # a zero-lifetime success can still answer the waiting batch
        self.ports = SimpleNamespace(
            now=lambda: self.time,
            origin_timeout_s=timeout,
            start_origin_fetch=self.start,
            cancel_origin_fetch=self.cancel,
            reply_client=self.reply,
        )

    def note(self, line):
        self.trace.append(f"{self.time:g} {line[:320]}")

    def check(self, condition, message):
        if not condition:
            self.fault = self.fault or message
            raise _Violation(self.fault)

    def call(self, callback, *args):
        try:
            result = callback(*args)
        except _Violation:
            raise
        except BaseException as exc:
            raise _Violation(self.fault or f"{getattr(callback, '__name__', type(callback).__name__)} "
                             f"raised {type(exc).__name__}: {str(exc)[:200]}") from exc
        _require(self.fault is None, self.fault)
        return result

    def start(self, key):
        self.note(f"start({key!r})")
        self.check(type(key) is str and key in self.requests.values(), "fetch for an unrequested key")
        self.check(key not in self.live, f"duplicate concurrent origin fetch for {key!r}")
        sequence = len(self.fetches) + 1
        fetch_id = f"origin-{sequence}"
        self.fetches[fetch_id] = _Fetch(key, self.time + self.timeout, f"{key} | revision {sequence}")
        self.live[key] = fetch_id
        return fetch_id

    def retire(self, fetch_id):
        fetch = self.fetches[fetch_id]
        fetch.retired = True
        if self.live.get(fetch.key) == fetch_id:
            del self.live[fetch.key]

    def cancel(self, fetch_id):
        self.note(f"cancel({fetch_id!r})")
        self.check(type(fetch_id) is str and fetch_id in self.fetches, "cancel for an unknown origin attempt")
        self.retire(fetch_id)

    def reply(self, request_id, body):
        self.note(f"reply({request_id!r}, {body!r})")
        self.check(type(request_id) is str and request_id in self.requests, "reply for an unknown request")
        self.check(request_id not in self.replies, f"duplicate client reply for {request_id!r}")
        self.check(body is None or type(body) is str, "reply must be a verbatim body or a temporary failure")
        key = self.requests[request_id]
        receipt = self.receipts.get(key)
        self.check(body is None or (self.delivering == (key, body)) or (
            receipt is not None and receipt.body == body and self.time < receipt.expires
        ), f"ineligible body for {key!r} (purged, expired, retired, or wrong key): {body!r}")
        self.replies[request_id] = body

    def read(self, key):
        request_id = f"read-{len(self.requests) + 1}"
        self.requests[request_id] = key
        self.note(f"read {request_id} {key!r}")
        self.call(self.manager.on_client_request, request_id, key)
        return request_id

    def purge(self, key):
        self.note(f"purge {key!r}")
        self.receipts.pop(key, None)
        if key in self.live:
            self.retire(self.live[key])
        self.call(self.manager.on_purge, key)

    def report(self, fetch_id, response):
        fetch = self.fetches[fetch_id]
        eligible = not fetch.retired and self.time < fetch.deadline
        self.note(f"origin {fetch_id} {fetch.key!r} {response!r} (eligible={eligible})")
        self.retire(fetch_id)
        if eligible and response is not None:
            self.receipts[fetch.key] = _Receipt(response.body, self.time + response.fresh_s + response.grace_s)
            self.delivering = fetch.key, response.body
        try:
            self.call(self.manager.on_origin_result, fetch_id, response)
        finally:
            self.delivering = None

    def success(self, fetch_id, fresh=3, grace=6, *, body=None):
        reply = self.contract.OriginResponse(self.fetches[fetch_id].body if body is None else body, fresh, grace)
        self.report(fetch_id, reply)
        return reply

    def advance_to(self, when):
        self.tick(when - self.time)

    def tick(self, dt=0.0):
        self.time += dt
        self.note("tick")
        for fetch_id in list(self.live.values()):
            if self.time >= self.fetches[fetch_id].deadline:
                self.retire(fetch_id)
        self.call(self.manager.on_clock_tick, self.time)

    def wait(self, ready, *, span=0.75, step=0.0625):
        """Allow immediate reaction or a run of frequent scheduler ticks."""
        deadline = self.time + span
        while not ready() and self.time < deadline:
            self.tick(min(step, deadline - self.time))
        return bool(ready())

    def attempt(self, key):
        _require(self.wait(lambda: key in self.live), f"no origin fetch for {key!r}")
        return self.live[key]

    def expect(self, requests, body, context):
        _require(self.wait(lambda: all(req in self.replies for req in requests)),
                 f"{context}: client reply did not arrive")
        _require(all(self.replies[req] == body for req in requests), f"{context}: did not receive the expected body")


def _overlap_and_duplicate(r):
    a, b = "/bundle/app.js", "/bundle/app.js.map"
    for _ in range(5):
        r.read(a)
        r.read(b)
    r.wait(lambda: a in r.live and b in r.live)
    for key in (b, a):
        if key in r.live:
            fetch = r.live[key]
            response = r.success(fetch)
            r.report(fetch, response)
    r.tick()


def _purge_during_refresh(r, replacement_first):
    a, b = "/shop/availability", "/shop/availability.json"
    r.read(a)
    r.read(b)
    r.wait(lambda: a in r.live and b in r.live)
    for key in (a, b):
        if key in r.live:
            r.success(r.live[key], fresh=1, grace=16)
    r.tick(1.25)
    r.read(a)
    r.wait(lambda: a in r.live)
    obsolete = r.live.get(a)
    r.purge(a)
    r.read(a)
    r.read(b)
    r.wait(lambda: a in r.live)
    if replacement_first and a in r.live:
        r.success(r.live[a])
    if obsolete is not None:
        old = r.success(obsolete, fresh=60, grace=60)
        r.report(obsolete, old)
    r.read(a)
    if not replacement_first and a in r.live:
        r.success(r.live[a])
    r.read(a)
    r.tick(0.25)  # Let tick-driven engines expose any incorrect replies.


def _fresh_and_grace(r):
    key = "/assets/promo-banner"
    batch = [r.read(key) for _ in range(7)]
    first = r.attempt(key)
    _require(not any(req in r.replies for req in batch), "cold reads failed before a healthy origin replied")
    # Receipt time, not launch time, determines the cache lifetime.
    r.tick(1.25)
    received = r.time
    r.success(first, fresh=2.5, grace=3.75, body="")
    r.expect(batch, "", "healthy cold batch")
    r.advance_to(received + 1.875)
    count = len(r.fetches)
    r.expect([r.read(key) for _ in range(4)], "", "fresh hit (including an empty body)")
    r.tick(0.0625)
    _require(len(r.fetches) == count == 1, "fresh hits unnecessarily fetched from origin")

    # Revalidation is deliberately slower than the remaining grace.
    r.advance_to(received + 4.25)
    stale = [r.read(key) for _ in range(8)]
    r.expect(stale, "", "stale reads held behind revalidation")
    refresh = r.attempt(key)
    _require(refresh != first, "stale burst did not start revalidation")
    r.advance_to(received + 6.25)
    now_expired = [r.read(key) for _ in range(3)]
    r.tick(0.125)
    _require(not any(req in r.replies for req in now_expired), "expired reads failed before a healthy refresh replied")
    newer = r.success(refresh, fresh=8, grace=0).body
    r.expect(now_expired, newer, "expired reads joined the pending refresh")
    r.expect([r.read(key)], newer, "fresh hit after revalidation")
    _require(len(r.fetches) == 2, "fresh/stale bursts did not reuse a single refresh")


def _idle_expiry(r):
    key = "/media/no-grace"
    batch = [r.read(key) for _ in range(2)]
    first = r.attempt(key)
    received = r.time
    body = r.success(first, fresh=2, grace=0).body
    r.expect(batch, body, "initial zero-grace fill")
    r.advance_to(received + 2)
    expired = [r.read(key) for _ in range(3)]
    second = r.attempt(key)
    _require(second != first, "expired object did not start a replacement fetch")
    r.expect(expired, r.success(second).body, "idle expiry without a stale read")


def _parallel_cold_purge(r):
    a, b = "/catalog/page", "/catalog/page/next"
    waiting = [r.read(a) for _ in range(3)]
    old = r.attempt(a)
    other = [r.read(b) for _ in range(3)]
    sibling = r.attempt(b)
    r.purge(a)
    after = [r.read(a) for _ in range(3)]
    replacement = r.attempt(a)
    _require(replacement != old, "purged cold attempt blocked a replacement")
    b_body = r.success(sibling, fresh=10).body
    r.expect(other + [r.read(b)], b_body, "parallel key survives purge")
    r.success(old)
    a_body = r.success(replacement).body
    r.expect(after, a_body, "post-purge reads")
    _require(r.wait(lambda: all(req in r.replies for req in waiting)), "purge stranded pre-purge waiters")
    _require(all(r.replies[req] in (None, a_body) for req in waiting), "purge answered from an obsolete attempt")
    r.expect([r.read(a)], a_body, "post-purge fill remained cached")


def _recover(r, keys, *, pending=()):
    """Restore prompt successes and real client demand, not an expected retry policy."""
    due = r.time
    stop = r.time + 150
    probes = {key: [] for key in keys}
    while r.time < stop:
        if r.time >= due:
            for key in keys:
                if not probes[key] or probes[key][-1] in r.replies:
                    probes[key].append(r.read(key))
            due = r.time + 1
        for fetch in list(r.live.values()):
            r.success(fetch, fresh=12, grace=3)
        if all(req in r.replies for req in pending) and all(
            any(r.replies.get(req) is not None for req in probes[key]) for key in keys
        ):
            return
        r.tick(0.125)
    raise _Violation("origin recovered but client requests stayed stalled or unsuccessful")


def _silent_origin(r, late_before_recovery):
    a, b = "/live/lineup", "/static/venue"
    waiting = [r.read(a) for _ in range(8)]
    silent = r.attempt(a)
    sibling = r.read(b)
    body = r.success(r.attempt(b), fresh=500).body
    r.expect([sibling], body, "an unrelated key blocked behind a silent fetch")
    r.tick(r.timeout + 0.25)
    # The transport surfaces a success after the edge deadline. It is not a
    # valid fallback, including when a new reader arrives right afterwards.
    if late_before_recovery:
        r.success(silent, fresh=40)
    waiting.append(r.read(a))
    _recover(r, (a,), pending=waiting)
    if not late_before_recovery:
        # Recovery did not rely on a callback from the silent attempt.
        receipt = r.receipts[a]
        r.success(silent, fresh=40)
        r.expect([r.read(a)], receipt.body, "late timed-out report after recovery")
    r.expect([r.read(b)], body, "healthy sibling after timeout")


def _failure_burst(r):
    key = "/route/arrivals"
    initial = r.read(key)
    body = r.success(r.attempt(key), fresh=1, grace=4).body
    r.expect([initial], body, "initial origin success")
    r.tick(1.25)
    stale = r.read(key)
    r.expect([stale], body, "stale body during refresh")
    r.report(r.attempt(key), None)
    count = len(r.fetches)

    def failing_reads(quantity):
        batch = []
        for _ in range(quantity):
            batch.append(r.read(key))
            # Fail eagerly even if reconciliation requires a tick. Verify
            # suppression over a burst, not a specific retry time or budget.
            r.tick(0.015625)
            if key in r.live:
                r.report(r.live[key], None)
        return batch

    r.expect(failing_reads(28), body, "revalidation failure lost usable stale content")
    _require(len(r.fetches) - count <= 4, "transient failure caused an origin retry storm")
    r.tick(4)
    cold = [r.read(key) for _ in range(6)]
    # Explicit cold failure as well as stale failure. A cooldown may still
    # be active; allow an early temporary error or a deferred shared retry.
    if r.wait(lambda: key in r.live, span=16):
        r.report(r.live[key], None)
    _recover(r, (key,), pending=cold)


def _reported_cold_failure(r):
    key = "/schedules/archive"
    batch = [r.read(key) for _ in range(5)]
    fetch = r.attempt(key)
    r.report(fetch, None)
    if r.wait(lambda: key in r.live, span=8):
        r.report(r.live[key], None)
    _recover(r, (key,), pending=batch)


def _late_without_tick(r):
    key = "/releases/channel"
    queued = [r.read(key) for _ in range(4)]
    late = r.attempt(key)
    # An origin callback can be the first event delivered at its deadline.
    r.time += r.timeout
    r.success(late, fresh=70)
    queued.append(r.read(key))
    _recover(r, (key,), pending=queued)


def _interleave(r, seed):
    rng = random.Random(seed)
    keys = [f"/edge/{suffix}" for suffix in rng.sample(range(1000, 4000), 4)]
    a, b = keys[:2]
    warm = {key: [r.read(key) for _ in range(rng.randrange(2, 6))] for key in keys}
    launched = {key: r.attempt(key) for key in keys}
    warm_bodies = {}
    for key in rng.sample(keys, len(keys)):
        r.tick(rng.choice((0.0, 0.0625)))
        warm_bodies[key] = r.success(launched[key], fresh=rng.choice((1, 1.25, 1.5)),
                                    grace=rng.choice((3, 4, 6))).body
    last_receipt = r.time
    for key in keys:
        r.expect(warm[key], warm_bodies[key], "fuzz warmup")

    r.advance_to(last_receipt + 1.625)
    stale = {key: [r.read(key) for _ in range(rng.randrange(2, 6))] for key in rng.sample(keys, len(keys))}
    for key in keys:
        r.expect(stale[key], warm_bodies[key], "fuzz stale burst")
    old = r.attempt(a)
    other = r.attempt(b)
    r.purge(a)
    first_batch = [r.read(a) for _ in range(rng.randrange(2, 5))]
    middle = r.attempt(a)
    r.purge(a)
    final_batch = [r.read(a) for _ in range(rng.randrange(2, 5))]
    latest = r.attempt(a)
    _require(len({old, middle, latest}) == 3, "purge failed to replace overlapping origin attempts")
    # Back-to-back purges create several retired attempts. A late failure
    # belongs only to its attempt, not to the new readers of the same key.
    sibling_bytes = r.fetches[other].body
    events = [lambda: r.report(old, None), lambda: r.success(middle, fresh=40), lambda: r.success(other)]
    rng.shuffle(events)
    for event in events:
        event()
    current_bytes = r.success(latest, fresh=5).body
    r.expect(final_batch, current_bytes, "fuzz late report must not disturb the newest batch")
    r.expect([r.read(a)], current_bytes, "fuzz latest body remained cached")
    r.expect([r.read(b)], sibling_bytes, "fuzz unrelated refresh survived purges")
    r.report(middle, None)
    r.success(old, fresh=70)
    _require(r.wait(lambda: all(req in r.replies for req in first_batch)), "repeated purge stranded readers")

    # Mix same-instant bursts, exact-key invalidation, deadline jumps, and
    # replayed transport reports. Drive all replies through the physical ledger.
    prior_reports = {}
    for _ in range(75):
        roll = rng.randrange(11)
        key = rng.choice(keys)
        if roll < 4:
            for _ in range(rng.randrange(1, 7)):
                r.read(key)
        elif roll < 6:
            r.purge(key)
        elif roll < 9 and r.live:
            fetch = rng.choice(sorted(r.live.values()))
            if roll == 6:
                prior_reports[fetch] = None
                r.report(fetch, None)
            else:
                prior_reports[fetch] = r.success(fetch, fresh=rng.choice((0.5, 2, 6)),
                                                  grace=rng.choice((0, 1, 5)))
        elif roll == 9:
            obsolete = sorted(fetch for fetch, record in r.fetches.items() if record.retired)
            fetch = rng.choice(obsolete)
            if fetch in prior_reports:
                r.report(fetch, prior_reports[fetch])
            else:
                r.success(fetch, fresh=60)
        else:
            r.tick(rng.choice((0.0, 0.125, 0.5, 1.5, r.timeout)))
    _recover(r, keys, pending=tuple(r.requests))


def _candidate(module):
    factory = getattr(module, "EdgeCache", None)
    if not isinstance(factory, type):
        raise InvalidCandidate("solution.py must define EdgeCache")
    signatures = [("EdgeCache", factory, (None,))]
    for name, arity in (("on_client_request", 2), ("on_origin_result", 2),
                        ("on_purge", 1), ("on_clock_tick", 1)):
        callback = getattr(factory, name, None)
        if not callable(callback) or inspect.iscoroutinefunction(callback):
            raise InvalidCandidate(f"missing synchronous callback {name}")
        descriptor = inspect.getattr_static(factory, name)
        bound = isinstance(descriptor, (staticmethod, classmethod))
        signatures.append((name, callback, (None,) * (arity + (0 if bound else 1))))
    for name, callback, args in signatures:
        try:
            inspect.signature(callback).bind(*args)
        except (TypeError, ValueError) as exc:
            raise InvalidCandidate(f"invalid signature for {name}: {exc}") from exc
    return factory


@dataclass(frozen=True)
class _Case:
    name: str
    probe: Callable[..., None]
    timeout: float = 4.0
    args: tuple = ()
    seed: int | None = None


def _gate(contract, factory, cases):
    for count, case in enumerate(cases, 1):
        run = _Edge(contract, case.timeout)
        run.note(f"begin {case.name}")
        try:
            run.manager = run.call(factory, run.ports)
            case.probe(run, *case.args)
        except _Violation as exc:
            example = {"scenario": case.name, "timeout_s": case.timeout, "trace": list(run.trace)}
            if case.seed is not None:
                example["case_seed"] = case.seed
            return {"passed": False, "checks_run": count, "failure": str(exc), "counterexample": example}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("edge_cache_revalidation_engine")
class EdgeCacheRevalidationKernel:
    name = "edge_cache_revalidation_engine"

    def evaluate_module(self, candidate_module, *, seed=20261124):
        import contract  # Staged by the grader; not needed at plugin discovery.

        factory = _candidate(candidate_module)
        rng = random.Random(seed)
        fuzz = []
        for i in range(1, 21):
            case_seed = rng.getrandbits(64)
            fuzz.append(_Case(f"edge-interleaving-{i:02}", _interleave,
                              rng.choice((3.25, 4.0, 5.5)), (case_seed,), case_seed))
        cases = {
            "gate1_safety": [
                _Case("overlapping-cold-reads-and-duplicate-report", _overlap_and_duplicate),
                _Case("purge-old-result-before-replacement", _purge_during_refresh, args=(False,)),
                _Case("purge-old-result-after-replacement", _purge_during_refresh, args=(True,)),
            ],
            "gate2_usability": [
                _Case("fresh-hits-and-stale-while-revalidate", _fresh_and_grace),
                _Case("independent-keys-and-purged-cold-waiters", _parallel_cold_purge),
                _Case("idle-expiry-without-grace", _idle_expiry),
            ],
            "gate3_self_healing": [
                _Case("silent-origin-recovery-before-late-success", _silent_origin, timeout=2.75, args=(False,)),
                _Case("silent-origin-late-success-before-recovery", _silent_origin, timeout=3.25, args=(True,)),
                _Case("late-completion-before-timer-delivery", _late_without_tick, timeout=1.875),
                _Case("transient-failures-with-stale-and-expired-content", _failure_burst, timeout=3.5),
                _Case("reported-failure-on-cold-fill", _reported_cold_failure),
            ],
            "gate4_fuzz_interleaving": fuzz,
        }
        return {name: _gate(contract, factory, probes) for name, probes in cases.items()}
