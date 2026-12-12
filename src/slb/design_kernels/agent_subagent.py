"""Drive the public world ports; never inspect the orchestrator's bookkeeping."""

from __future__ import annotations

import inspect
import random
from collections import deque
from copy import deepcopy
from types import SimpleNamespace

from . import InvalidCandidate, register_design_kernel


class _Violation(Exception):
    """A reproducible difference between the external trace and the user's intent."""


def _require(ok, message):
    if not ok:
        raise _Violation(message)


class _Pool:
    """Physical pool. In particular a terminal event frees a slot *before* delivery."""

    def __init__(self, run, capacity):
        self._r = run
        self._capacity = capacity
        self.live = {}  # physical ID -> topic; a stop frees the slot immediately
        self.launched = {}
        self.mail = []

    def ports(self):
        # Normal attribute access sees only the public physical interface, not
        # the oracle or its worker registry. The local grader is not a sandbox.
        return SimpleNamespace(now=self.now, max_concurrent_workers=self._capacity,
                               spawn_worker=self.spawn_worker, stop_worker=self.stop_worker,
                               send_to_worker=self.send_to_worker, reply_to_user=self.reply_to_user)

    def now(self):
        return self._r.time

    def spawn_worker(self, topic, instruction, *, key=None):
        r = self._r
        r.note(f"spawn({topic!r})")
        r.check(len(self.live) < self._capacity, "attempted to exceed the physical pool quota")
        r.check(isinstance(instruction, str) and instruction.strip(), "empty worker instruction")
        r.check(topic in r.intent and r.intent[topic] == "wanted", f"unrequested work: {topic!r}")
        r.check(topic not in r.executed, f"duplicate execution of {topic!r}")
        worker = f"worker-{len(self.launched) + 1}"
        self.launched[worker] = self.live[worker] = topic
        r.executed.add(topic)
        return worker

    def stop_worker(self, worker_id, *, graceful=True):
        r = self._r
        r.note(f"stop({worker_id!r})")
        r.check(worker_id in self.launched, "stopped an unknown worker")
        if worker_id not in self.live:
            return
        topic = self.live.pop(worker_id)
        if r.intent.get(topic) == "wanted" and worker_id in r.silent:
            r.intent[topic] = "failed"
        else:
            r.check(r.intent.get(topic) == "cancelled", f"stopped healthy sibling/work: {topic!r}")

    def send_to_worker(self, worker_id, message):
        r = self._r
        r.note(f"send({worker_id!r}, {message!r})")
        r.check(worker_id in self.live, "message delivered to retired worker")
        # Guidance is free-form; only an actual user clarification is destination-bound.
        for answer, recipient in r.answers.items():
            if answer in message:
                r.check(worker_id == recipient, "clarification sent to the wrong worker")
        self.mail.append((worker_id, message))

    def reply_to_user(self, text, *, kind, facts=None):
        self._r.reply(text, kind, facts)


class _Run:
    """An independent ledger of external directives, pool occupancy and delivered events."""

    def __init__(self, contract, capacity):
        self.contract = contract
        self.time = 0.0
        self.world = _Pool(self, capacity)
        self.agent = None
        self.tick_after_input = True
        self.intent = {}  # no contestant state: what did the user still want?
        self.executed = set()
        self.silent = set()  # workers the service has deliberately abandoned
        self.results = []
        self.forbidden = []
        self.answers = {}
        self.replies = []
        self.batch_start = 0
        self.ids = 0
        self.trace = deque(maxlen=48)
        self.fault = None

    def note(self, line):
        self.trace.append(f"{self.time:g} {line[:220]}")

    def check(self, ok, message):
        # A candidate catching a quota error does not erase the attempted breach.
        if not ok:
            self.fault = self.fault or message
            raise _Violation(self.fault)

    def call(self, function, *args):
        try:
            result = function(*args)
        except _Violation:
            raise
        except BaseException as exc:
            raise _Violation(f"{function.__name__} raised {type(exc).__name__}: {str(exc)[:300]}") from exc
        _require(self.fault is None, self.fault)
        return result

    def expected(self):
        active = set(self.world.live.values())
        return {"active": active, "queued": {t for t, v in self.intent.items() if v == "wanted"} - active,
                **{k: {t for t, v in self.intent.items() if v == k}
                   for k in ("completed", "failed", "cancelled")}}

    def reply(self, text, kind, facts):
        self.note(f"reply {kind!r}: {text!r} {facts!r}")
        self.check(kind in ("ack", "status", "clarification_request", "answer", "summary", "alert"),
                   f"unknown reply kind {kind!r}")
        self.check(isinstance(text, str) and text.strip(), "empty user reply")
        self.check(facts is None or isinstance(facts, dict), "reply facts must be a dictionary")
        facts = {} if facts is None else deepcopy(facts)
        for token in self.forbidden:
            self.check(token not in text and token not in str(facts), "stale worker artifact in user reply")
        expected = self.expected()
        for key, actual in expected.items():
            if kind not in ("status", "summary") and key != "completed":
                # Only status and summary are snapshots. In particular, a design
                # may alert the user about a timeout *before* sending the stop.
                continue
            if kind in ("summary", "status") and key != "queued":
                self.check(key in facts, f"missing {key} facts in {kind}")
            if key in facts:
                labels = facts[key]
                self.check(isinstance(labels, (list, tuple)) and all(isinstance(t, str) for t in labels),
                           f"{key} must be a collection of topic labels")
                reported = set(labels)
                self.check(len(labels) == len(reported), f"duplicate label in {key}")
                # A conversational update need not enumerate every topic. Snapshots must.
                self.check(reported == actual if kind in ("summary", "status") else reported <= actual,
                           f"untrue {key} in {kind}: {sorted(reported)}; world has {sorted(actual)}")
        if kind == "summary":
            self.check(self.intent and not expected["active"] and not expected["queued"],
                       "premature batch summary")
            self.check(not self.since(self.batch_start, "summary"), "duplicate final summary")
        self.replies.append((kind, text, facts))

    def since(self, mark, kind):
        return [(text, facts) for k, text, facts in self.replies[mark:] if k == kind]

    def tick(self, seconds=0.0):
        self.time += seconds
        self.call(self.agent.on_clock_tick, self.time)

    def until(self, ready, reason):
        # Give deferred/tick-based implementations a chance to act. Normal
        # traffic is quick; the hang probe below advances much further.
        for dt in (0.25,) * 40 + (1.0,) * 10:
            if ready():
                return
            self.tick(dt)
        _require(ready(), reason)

    def deliver(self, msg):
        self.note(f"user {msg.msg_id} {msg.kind}: {msg.topic or msg.ref_worker_label or ''} {msg.topics}")
        self.call(self.agent.on_user_message, msg)
        if self.tick_after_input:
            self.tick()

    def user(self, kind, text="", *, topic=None, topics=(), ref_worker_label=None, answer=None):
        self.ids += 1
        m = self.contract.UserMessage(self.time, f"m{self.ids}", kind, text, topic, tuple(topics),
                                      ref_worker_label, answer)
        if kind == "request":
            if "wanted" not in self.intent.values():
                self.intent.clear()
                self.executed.clear()
                self.results.clear()
                self.batch_start = len(self.replies)
            for label in topics or (topic,):
                self.intent.setdefault(label, "wanted")
        elif kind == "cancel_all":
            self.intent.update((t, "cancelled") for t in self.intent if self.intent[t] == "wanted")
        elif kind in ("cancel_topic", "redirect") and self.intent.get(topic) == "wanted":
            self.intent[topic] = "cancelled"
            if kind == "redirect":
                self.intent[topics[0]] = "wanted"
        self.deliver(m)
        return m

    def event(self, worker, kind, *, text="", result=None, question=None, error=None, late=False):
        self.note(f"event {worker} {kind}: {result or question or error or ''}")
        if late:
            # Exactly one in-flight artifact may outlive the physical worker.
            assert worker not in self.world.live and (result or question)
            self.forbidden.append(result or question)
        else:
            topic = self.world.live[worker]
            if kind in ("completed", "failed", "stopped"):
                del self.world.live[worker]
                self.intent[topic] = "completed" if kind == "completed" else "failed"
                if kind == "completed":
                    self.results.append(result)
        ev = self.contract.WorkerEvent(self.time, worker, kind, text=text, result=result, question=question, error=error)
        self.call(self.agent.on_worker_event, ev)
        if self.tick_after_input:
            self.tick()

    def running(self, n=1):
        self.until(lambda: len(self.world.live) >= n, f"did not dispatch {n} worker(s) for parallel progress")
        return sorted(self.world.live, key=self.world.live.get)

    def withdrawn(self, worker):
        self.until(lambda: worker not in self.world.live, "withdrawn worker still occupies a slot")

    def late(self, worker):
        self.tick(0.125)  # delivered at a strictly later instant than the stop signal
        self.event(worker, "completed", result=f"superseded-artifact/{worker}/obsolete", late=True)

    def status(self):
        mark = len(self.replies)
        self.user("status_check", "Where do the investigations stand?")
        self.until(lambda: self.since(mark, "status"), "no live status response")

    def ask(self, worker):
        topic = self.world.live[worker]
        question = f"Which edition should I use for {topic}?"
        mark = len(self.replies)
        self.event(worker, "need_input", question=question)
        self.until(lambda: any(question in text and facts.get("topic") == topic
                               for text, facts in self.since(mark, "clarification_request")),
                   "worker's question did not reach the user with the right topic")

    def clarify(self, worker):
        topic = self.world.live[worker]
        answer = f"use-edition/{topic}/current"
        self.answers[answer] = worker
        self.user("clarification", f"Regarding {topic}:", ref_worker_label=topic, answer=answer)
        self.until(lambda: any(w == worker and answer in message for w, message in self.world.mail),
                   "user's clarification did not reach the blocked worker")

    def finish(self, worker):
        self.event(worker, "completed", result=f"finding/{self.world.live[worker]}/{worker}/verified")

    def settled(self, *, report=True):
        """Progress must be autonomous: no status poll to coax out the summary."""
        self.until(lambda: not self.world.live and "wanted" not in self.intent.values(), "work leaked at settle")
        if report:
            self.until(lambda: self.since(self.batch_start, "summary"), "no final summary for settled work")
            for token in self.results:
                self.until(lambda: any(token in text or token in str(facts)
                                       for _, text, facts in self.replies[self.batch_start:]),
                           f"worker result never reported: {token}")
        self.tick(30.0)  # a later wake must not re-open or summarize the batch twice

    def reap(self, worker):
        # No sleep or wall-clock timeout. Jump progressively from human-scale
        # pauses to a clearly abandoned investigation, without dictating a timer.
        for dt in (0.25, 1.0, 10.0, 60.0, 600.0, 3600.0, 21600.0):
            self.note(f"ticking at {dt:g}s intervals; no worker event")
            for _ in range(32):
                if worker not in self.world.live:
                    return
                self.tick(dt)
        _require(worker not in self.world.live, "silent worker never reaped (leaked pool slot)")


def _replay_and_retire(r):
    original = r.user("request", "Compare timetable options.", topic="rail")
    old, = r.running()
    r.deliver(original)  # transport redelivery
    r.user("request", "Still looking into the rail options?", topic="rail")
    r.user("cancel_topic", "Leave rail out.", topic="rail")
    r.withdrawn(old)
    r.settled(report=False)
    r.deliver(original)  # a replay, not a new session
    r.tick(1.0)
    fresh = r.user("request", "Use the new summer timetable.", topic="rail")
    worker, = r.running()
    r.late(old)  # same *label* now has legitimate work; worker ID matters
    r.status()
    r.finish(worker)
    r.settled(report=False)
    r.deliver(fresh)
    r.tick(1.0)
    r.status()  # a late artifact must not silently change the eventual facts either


def _saturated_withdrawal(r):
    topics = ("venues", "fares", "passes", "lodging", "meals")
    original = r.user("request", "Work out the retreat budget.", topics=topics)
    workers = r.running()
    r.deliver(original)
    queued = next(t for t in topics if t not in r.world.live.values())
    r.user("cancel_topic", "Remove the item not yet investigated.", topic=queued)
    r.user("cancel_all", "Stop planning the retreat.")
    for w in workers:
        r.withdrawn(w)
        r.late(w)
    r.deliver(original)
    r.settled(report=False)
    r.status()


def _superseded(r):
    r.user("request", "Investigate the coastal route.", topic="coast")
    old, = r.running()
    change = r.user("redirect", "Consider the inland route instead.", topic="coast", topics=("inland",))
    r.withdrawn(old)
    r.deliver(change)
    new, = r.running()
    r.late(old)
    r.status()
    r.finish(new)
    r.settled(report=False)


def _abandon(r):
    r.user("request", "Check the archived guide.", topic="guide")
    worker, = r.running()
    r.silent.add(worker)
    r.reap(worker)
    r.late(worker)
    r.settled(report=False)


def _quick(r, token):
    mark = len(r.replies)
    r.user("quick_question", f'Please repeat the booking code "{token}".')
    r.until(lambda: any(token in text for text, _ in r.since(mark, "answer")),
            "no relevant answer to the quick question during worker activity")


def _conversation(r):
    r.user("request", "Compare train and hotel availability.", topics=("trains", "hotels"))
    a, b = r.running(2)  # no terminal event has been delivered
    r.event(a, "started")
    r.event(b, "progress", text="Waiting for a quote.")
    _quick(r, "DOVETAIL")
    r.status()
    r.ask(a)
    r.ask(b)
    r.status()
    r.clarify(b)  # answer the questions out of order
    r.finish(b)
    r.status()
    r.clarify(a)
    r.finish(a)
    r.settled()


def _change_plan(r, change):
    r.user("request", "Check the proposed itinerary.", topics=("coast", "city"))
    worker, sibling = r.running(2)
    label = r.world.live[worker]
    r.user(change, "Change the itinerary.", topic=label, topics=("hills",) if change == "redirect" else ())
    r.withdrawn(worker)
    r.late(worker)
    _require(sibling in r.world.live, "healthy sibling did not survive the change")
    r.finish(sibling)
    if change == "redirect":
        new, = r.running()
        r.finish(new)
    r.settled()
    r.status()


def _crash_and_backlog(r):
    r.user("request", "Investigate meeting arrangements.", topics=("rooms", "access", "lunch", "parking"))
    a, b = r.running(2)
    r.event(a, "failed", error="Calendar service disconnected.")
    r.finish(b)
    for _ in range(2):
        r.finish(r.running()[0])
    r.settled()
    r.status()


def _blocked_pool(r):
    # Even with *all* slots silent, unapplied demand must eventually run.
    r.user("request", "Fetch last year's brochure.", topic="brochure")
    silent, = r.running()
    r.silent.add(silent)
    r.user("request", "Also find a current map.", topic="map")
    r.status()
    r.reap(silent)
    r.late(silent)
    other, = r.running()
    r.finish(other)
    r.settled()
    r.status()
    r.user("request", "Look up new opening times.", topic="hours")
    r.finish(r.running()[0])
    r.settled()


def _interleave(r, seed):
    """Adaptive schedule: choose physical IDs from whatever the design launched.

    Vary labels, capacity, request grouping, event order and race winners;
    guarantee a saturation burst, a stale completion, a crash and a silent
    worker even if the entrant uses a different dispatch order than our refs.
    """
    rng = random.Random(seed)
    labels = [f"{t}-{rng.randrange(10000)}" for t in (
        "schedule", "shelter", "access", "cost", "staff", "travel", "weather", "venue", "supplies")]
    rng.shuffle(labels)
    first, middle, backlog = labels[:2], labels[2:5], labels[5:]
    msg = r.user("request", "Investigate the initial proposals.", topics=first)
    if rng.getrandbits(1):
        r.deliver(msg)
    for group in (middle, backlog):
        r.tick(rng.choice((0.0, 0.25, 0.5)))
        r.user("request", "Include these in the same review.", topics=group)
    workers = r.running(2)
    victim, slow = rng.sample(workers, 2)
    r.silent.add(slow)
    topic = r.world.live[victim]
    _quick(r, f"booking-{rng.randrange(1000000)}")
    # need_input can beat the withdrawal, or be the single delayed artifact
    # after it. In the latter branch deliver a late completion on a second stop.
    question_first = bool(rng.getrandbits(1))
    if question_first:
        r.ask(victim)
    change = rng.choice(("redirect", "cancel_topic"))
    r.user(change, "The plan changed.", topic=topic, topics=(f"alternative-{seed}",) if change == "redirect" else ())
    r.withdrawn(victim)
    if question_first:
        r.late(victim)
    else:
        r.event(victim, "need_input", question=f"withdrawn-question/{seed}", late=True)
        next_victim = rng.choice([w for w in r.running(2) if w != slow])
        r.user("cancel_topic", "Drop this as well.", topic=r.world.live[next_victim])
        r.withdrawn(next_victim)
        r.late(next_victim)
    # A human answering an older prompt must never unblock a different worker.
    stale_answer = f"old-answer/{seed}"
    r.answers[stale_answer] = victim
    r.user("clarification", "Reply to the earlier question.", ref_worker_label=topic, answer=stale_answer)

    # Mix crash, simultaneous completions, and completion winning a cancel.
    # Leave the silent worker alone while serving all other live/queued work.
    crash_at = rng.choice((0, 1, 2))
    step = 0
    slow_label = r.world.launched[slow]
    while any(t != slow_label and v == "wanted" for t, v in r.intent.items()):
        r.until(lambda: any(w != slow for w in r.world.live), "backlog starved behind silent worker")
        worker = rng.choice([w for w in r.running() if w != slow])
        label = r.world.live[worker]
        r.tick(rng.choice((0.0, 0.0, 0.25)))
        # Adjacent same-instant inputs sometimes arrive before another tick:
        # a pull design may have several observations to consume on waking.
        r.tick_after_input = bool(rng.getrandbits(1))
        if rng.getrandbits(1):
            r.event(worker, "progress", text="Checking the details.")
        if step == crash_at:
            r.event(worker, "failed", error="Service unavailable.")
        else:
            if step == 0 or rng.randrange(4) == 0:
                r.ask(worker)
                r.clarify(worker)
            r.finish(worker)
            if step < 2 or rng.getrandbits(1):
                r.user("cancel_topic", "Never mind if that already finished.", topic=label)
        if rng.randrange(3) == 0:
            r.status()
        step += 1
    r.reap(slow)
    r.late(slow)
    r.settled()
    r.status()


def _api(module):
    cls = getattr(module, "SubagentOrchestrator", None)
    if not isinstance(cls, type):
        raise InvalidCandidate("solution.py must define SubagentOrchestrator")
    calls = [(cls, (None,))]
    for name in ("on_user_message", "on_worker_event", "on_clock_tick"):
        fn = getattr(cls, name, None)
        if not callable(fn) or inspect.iscoroutinefunction(fn):
            raise InvalidCandidate(f"missing synchronous callback {name}")
        # Bind the method as Python would on an instance (also permits staticmethods).
        descriptor = inspect.getattr_static(cls, name)
        calls.append((fn, (None,) if isinstance(descriptor, (staticmethod, classmethod)) else (None, None)))
    for fn, args in calls:
        try:
            inspect.signature(fn).bind(*args)
        except (ValueError, TypeError) as exc:
            raise InvalidCandidate(f"invalid signature for {fn.__name__}: {exc}") from exc
    return cls


def _gate(contract, factory, cases):
    for count, (name, capacity, case, args) in enumerate(cases, 1):
        r = _Run(contract, capacity)
        try:
            r.agent = r.call(factory, r.world.ports())
            case(r, *args)
        except _Violation as exc:
            example = {"scenario": name, "capacity": capacity, "trace": list(r.trace)}
            if case is _interleave:
                example["case_seed"] = args[0]
            return {"passed": False, "checks_run": count, "failure": str(exc)[:500], "counterexample": example}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("agent_subagent_orchestration")
class AgentSubagentKernel:
    name = "agent_subagent_orchestration"

    def evaluate_module(self, candidate_module, *, seed=20261124):
        import contract  # staged by the grader, not present during plugin discovery

        factory = _api(candidate_module)
        rng = random.Random(seed)
        groups = {
            "gate1_safety": [
                ("replayed-directive", 2, _replay_and_retire, ()),
                ("superseded-route", 2, _superseded, ()),
                ("saturated-withdrawal", 2, _saturated_withdrawal, ()),
                ("abandoned-slot", 2, _abandon, ()),
            ],
            "gate2_usability": [
                ("live-conversation", 2, _conversation, ()),
                ("surgical-cancel", 2, _change_plan, ("cancel_topic",)),
                ("surgical-redirect", 2, _change_plan, ("redirect",)),
            ],
            "gate3_self_healing": [
                ("crash-with-backlog", 2, _crash_and_backlog, ()),
                ("stranded-backlog", 1, _blocked_pool, ()),
            ],
            "gate4_fuzz_interleaving": [
                (f"interleaving-{i:02}", rng.randint(2, 4), _interleave, (rng.getrandbits(64),))
                for i in range(1, 21)
            ],
        }
        return {gate: _gate(contract, factory, cases) for gate, cases in groups.items()}
