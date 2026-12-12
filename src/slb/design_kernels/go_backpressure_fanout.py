"""Black-box checks for bounded Go fanout and retained-history recovery."""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession


@dataclass(frozen=True)
class Reader:
    topic: str
    capacity: int
    policy: str
    cursor: int
    queued: tuple[int, ...] = ()
    dropped: int = 0
    gap: bool = False
    catching_up: bool = False


@dataclass(frozen=True)
class Model:
    """Logical oracle; keep whole topic logs and derive the visible window.

    Queues contain sequence numbers only. In-progress expiry is derived from
    the reader cursor and log length; it stays expired as the window advances
    until an explicit replay replaces that cursor. This model does not rely
    on production queue, retention or locking mechanics.
    """

    retention: int
    topics: tuple[tuple[str, tuple[str, ...]], ...] = ()
    readers: tuple[tuple[str, Reader], ...] = ()
    closed: bool = False

    def _floor(self, log: tuple[str, ...]) -> int:
        return max(0, len(log) - self.retention)  # Oldest usable replay cursor.

    @staticmethod
    def _message(log: tuple[str, ...], seq: int) -> dict:
        return {"code": "ok", "message": {"seq": seq, "payload": log[seq - 1]}}

    def apply(self, command: dict) -> tuple[Model, dict]:
        op, key = command["op"], command.get("id", "")
        ok = {"code": "ok"}
        if op == "close":
            return replace(self, closed=True), ok
        if self.closed and op in ("publish", "subscribe", "replay"):
            return self, {"code": "closed"}

        readers, topics = dict(self.readers), dict(self.topics)
        if op == "publish":
            topic = command["topic"]
            log = topics.get(topic, ()) + (command["payload"],)
            topics[topic] = log
            for name, reader in self.readers:
                if reader.topic != topic or reader.catching_up:
                    continue
                offered = reader.queued + (len(log),)
                queue = (offered[-reader.capacity:] if reader.policy == "drop_oldest"
                         else offered[:reader.capacity])
                discarded = len(offered) - len(queue)
                readers[name] = replace(reader, queued=queue, dropped=reader.dropped + discarded,
                                        gap=reader.gap or discarded > 0)
            return (replace(self, topics=tuple(sorted(topics.items())), readers=tuple(sorted(readers.items()))),
                    self._message(log, len(log)))

        if op == "inspect" and not key:
            return self, {**ok, "subscribers": len(readers)} if readers else ok
        reader = readers.get(key)
        if op == "subscribe":
            if reader is not None:
                return self, {"code": "exists"}
            topic = command["topic"]
            readers[key] = Reader(topic, command["capacity"], command["policy"], len(topics.get(topic, ())))
            return replace(self, readers=tuple(sorted(readers.items()))), ok
        if reader is None:
            return self, {"code": "missing"}
        if op == "unsubscribe":
            del readers[key]
            return replace(self, readers=tuple(sorted(readers.items()))), ok

        log = topics.get(reader.topic, ())
        expired = reader.catching_up and reader.cursor < self._floor(log)
        result = ok
        if op == "inspect":
            return self, {**ok, "status": {"cursor": reader.cursor, "pending": len(reader.queued),
                                          "dropped": reader.dropped, "gap": reader.gap or expired}}
        if op == "replay":
            cursor = max(command["after_seq"], reader.cursor)
            if cursor > len(log):
                return self, {"code": "invalid_cursor"}
            if cursor < self._floor(log):
                return self, {"code": "resync_required"}
            readers[key] = replace(reader, cursor=cursor, queued=(), gap=False, catching_up=cursor < len(log))
        elif op == "poll":
            if expired:
                return self, {"code": "resync_required"}
            if reader.catching_up:
                seq = reader.cursor + 1
                readers[key] = replace(reader, cursor=seq, catching_up=seq < len(log))
            elif reader.queued:
                seq = reader.queued[0]
                readers[key] = replace(reader, cursor=seq, queued=reader.queued[1:])
            else:
                return self, {"code": "closed" if self.closed else "empty"}
            result = self._message(log, seq)
        else:
            raise AssertionError(f"unexpected oracle command: {command!r}")
        return replace(self, readers=tuple(sorted(readers.items()))), result


def _same(expected: Any, actual: Any) -> bool:
    # True == 1 and False == 0 in Python, but neither is a count in this ABI.
    if type(expected) is not type(actual):
        return False
    if isinstance(expected, dict):
        return expected.keys() == actual.keys() and all(_same(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        return len(expected) == len(actual) and all(_same(a, b) for a, b in zip(expected, actual))
    return expected == actual


def _trace_response(response: dict) -> dict:
    # A malformed bridge response must not blow the worker's report budget
    # or inject non-finite numbers into the report's strict JSON encoder.
    try:
        serialized = json.dumps(response, allow_nan=False)
    except (ValueError, RecursionError):
        return {"invalid_json_value": repr(response)[:1500]}
    if len(serialized) > 24000:
        return {"truncated_json": serialized[:3000], "json_length": len(serialized)}
    return response


class Counterexample(Exception):
    pass


def _linearize(
    states: set[Model], commands: tuple[dict, ...], results: Any, spans: Any,
) -> tuple[set[Model], dict]:
    """Return every legal end state and a compact witness for the search."""
    frame: dict = {}
    n = len(commands)
    if (not isinstance(results, list) or len(results) != n or
            not isinstance(spans, list) or len(spans) != n or any(
                not isinstance(span, list) or len(span) != 2 or
                any(type(stamp) is not int for stamp in span) or not 0 < span[0] < span[1]
                for span in spans
            ) or len({stamp for span in spans for stamp in span}) != 2 * n):
        raise Counterexample("invalid concurrent history envelope")

    # Only response-before-invocation imposes order. Overlapping calls
    # may linearize either way, irrespective of their array indices.
    predecessors = [sum(1 << j for j in range(n) if spans[j][1] < start) for start, _ in spans]
    frame["must_follow"] = [[j for j in range(n) if pred & (1 << j)] for pred in predecessors]
    frontier = {(0, state) for state in states}
    for depth in range(n):
        successors = set()
        for mask, state in frontier:
            for i, command in enumerate(commands):
                bit = 1 << i
                if mask & bit or predecessors[i] & ~mask:
                    continue
                after, expected = state.apply(command)
                if _same(expected, results[i]):
                    successors.add((mask | bit, after))
        if not successors:
            frame["matched_prefix_lengths_up_to"] = depth
            frame["prior_possible_states"] = len(states)
            # Include counterfactual next replies from the longest legal
            # prefixes; one per command suffices to make a useful witness.
            examples: dict[int, str] = {}
            for mask, state in frontier:
                for i, command in enumerate(commands):
                    if not (mask & (1 << i) or predecessors[i] & ~mask):
                        _, expected = state.apply(command)
                        value = json.dumps(expected, sort_keys=True)
                        examples[i] = min(value, examples.get(i, value))
            frame["example_legal_next_results"] = {str(i): json.loads(v) for i, v in examples.items()}
            return set(), frame
        frontier = successors
    after_states = {state for _, state in frontier}
    frame["remaining_possible_states"] = len(after_states)
    return after_states, frame


class Trial:
    def __init__(self, session: ProcessSession, retention: int) -> None:
        self.session = session
        self.retention = retention
        self.states = {Model(retention)}
        self.trace: list[dict] = []
        self.saved: list[dict] = []

    def call(self, op: str, *, response_keys: tuple[str, ...] = (), **fields: Any) -> tuple[dict, dict]:
        request = {"op": op, **fields}
        frame = {"request": request}
        self.trace.append(frame)
        response = self.session.call(request)
        frame["response"] = _trace_response(response)
        if response.get("ok") is not True or response.keys() != {"ok", *response_keys}:
            raise Counterexample(f"malformed bridge response for {op}")
        return response, frame

    def step(self, op: str, **fields: Any) -> None:
        command = {"op": op, **fields}
        response, frame = self.call("step", command=command, response_keys=("result",))
        actual = response["result"]
        predictions = [state.apply(command) for state in self.states]
        matches = {state for state, expected in predictions if _same(expected, actual)}
        if not matches:
            alternatives = sorted({json.dumps(expected, sort_keys=True) for _, expected in predictions})
            frame["expected_results"] = [json.loads(result) for result in alternatives[:8]]
            frame["expected_result_count"] = len(alternatives)
            frame["prior_possible_states"] = len(self.states)
            raise Counterexample(f"unexpected {op} result for {fields!r}")
        self.states = matches
        self.saved.append(actual)

    def batch(self, *commands: dict) -> None:
        response, frame = self.call("batch", commands=list(commands), response_keys=("results", "spans"))
        matches, witness = _linearize(self.states, commands, response["results"], response["spans"])
        frame.update(witness)
        if not matches:
            raise Counterexample("concurrent history has no legal linearization")
        self.states = matches

    def check_saved(self) -> None:
        response, frame = self.call("saved", response_keys=("results",))
        actual = response["results"]
        if not isinstance(actual, list) or len(actual) != len(self.saved):
            frame["expected_result_count"] = len(self.saved)
            raise Counterexample("saved result history has the wrong length or shape")
        for i, (expected, again) in enumerate(zip(self.saved, actual)):
            if not _same(expected, again):
                frame["changed_step_index"] = i
                frame["original_result"] = expected
                raise Counterexample(f"previously returned result changed (step index {i})")

    def sub(self, key: str, topic: str, capacity: int, policy: str = "drop_oldest") -> None:
        self.step("subscribe", id=key, topic=topic, capacity=capacity, policy=policy)

    def pub(self, topic: str, payload: str) -> None:
        self.step("publish", topic=topic, payload=payload)

    def poll(self, key: str) -> None:
        self.step("poll", id=key)

    def replay(self, key: str, after: int = 0) -> None:
        self.step("replay", id=key, after_seq=after)

    def inspect(self, *keys: str) -> None:
        for key in keys:
            self.step("inspect", id=key)


def _capacity_overflow(t: Trial) -> None:
    t.sub("reader", "events", 1)
    t.inspect("reader")
    t.pub("events", "first")
    t.pub("events", "second")
    t.inspect("reader")
    t.poll("reader")
    t.poll("reader")
    t.inspect("reader")
    t.check_saved()


def _policies_and_topics(t: Trial) -> None:
    t.inspect("")
    t.pub("updates", "before subscription")
    t.sub("old", "updates", 2)
    t.sub("new", "updates", 2, "drop_newest")
    t.sub("side", "independent", 1)
    t.inspect("", "old", "new", "side")
    t.poll("new")
    t.pub("independent", "side/one")
    for payload in ("two\nlines", "", "四"):
        t.pub("updates", payload)
    t.sub("new", "independent", 4)  # A global duplicate cannot replace queued data or policy.
    t.inspect("", "old", "new", "side")
    t.poll("old")  # updates:3
    t.poll("new")  # updates:2
    t.poll("side")
    t.pub("independent", "side/two")
    t.pub("updates", "five")
    t.pub("updates", "six")
    t.inspect("old", "new", "side")
    for key in ("old", "new", "side"):
        for _ in range(3):
            t.poll(key)
    t.inspect("old", "new", "side")  # Draining does not clear Gap.
    t.check_saved()


def _closed_admission(t: Trial) -> None:
    t.sub("draining", "queued", 2)
    t.sub("already-empty", "empty", 2)
    t.pub("queued", "accepted")
    t.replay("unknown")
    t.step("close")
    t.pub("queued", "forbidden")
    t.sub("draining", "queued", 2)  # closed takes precedence over exists.
    t.sub("new", "queued", 2)
    t.replay("unknown", 1)
    t.replay("draining", (1 << 64) - 1)
    t.poll("unknown")
    t.poll("already-empty")
    t.inspect("", "draining", "unknown")
    t.poll("draining")
    t.poll("draining")
    t.inspect("")
    t.step("unsubscribe", id="draining")
    t.step("unsubscribe", id="draining")
    t.step("unsubscribe", id="already-empty")
    t.inspect("", "draining")
    t.check_saved()


def _slow_subscriber_progress(t: Trial) -> None:
    t.sub("fast", "service", 1)
    t.sub("slow-new", "service", 2, "drop_newest")
    t.sub("slow-old", "service", 3)
    t.pub("different", "preexisting")
    # No poll on either slow reader throughout the publishing workload. The
    # call deadline, not an elapsed-time performance threshold, tests liveness.
    for i in range(64):
        t.pub("service", f"event/{i}")
        t.poll("fast")
        if i in (2, 17, 63):
            t.inspect("fast", "slow-new", "slow-old")
    t.step("unsubscribe", id="slow-new")
    t.inspect("", "slow-new")
    t.poll("slow-new")
    t.replay("slow-new")
    t.step("unsubscribe", id="slow-new")
    t.sub("temporary", "different", 1)
    t.step("unsubscribe", id="temporary")  # Last reader leaves a non-empty topic.
    t.pub("different", "while readerless")  # Sequence continues even with no listeners.
    t.sub("slow-new", "different", 1)
    t.inspect("", "slow-new")
    t.poll("slow-new")
    t.pub("service", "final service event")
    t.inspect("slow-new", "slow-old")
    t.pub("different", "older excess")
    t.pub("different", "newest on rejoin")
    t.inspect("slow-new")
    t.step("close")
    for key, attempts in (("fast", 2), ("slow-new", 2), ("slow-old", 4)):
        for _ in range(attempts):
            t.poll(key)
    t.inspect("", "fast", "slow-new", "slow-old")
    t.check_saved()


def _replay_handoff(t: Trial) -> None:
    t.sub("reader", "audit", 1, "drop_newest")
    t.replay("reader", 1)  # Empty topic still has head 0.
    t.replay("reader")
    t.poll("reader")
    for i in range(1, 4):
        t.pub("audit", str(i))
    t.inspect("reader")
    t.replay("reader", (1 << 64) - 1)  # Invalid: old queued event and gap must survive.
    t.inspect("reader")
    t.poll("reader")  # ACK 1.
    t.poll("reader")
    t.pub("audit", "4")  # Pending 4 is discarded by successful replay.
    t.replay("reader")  # Requested 0, effective 1: never duplicate an ACK.
    t.inspect("reader")
    t.pub("audit", "5")
    t.inspect("reader")  # Catch-up has no live queue and no new capacity loss.
    t.poll("reader")
    t.pub("audit", "6")
    t.poll("reader")
    t.replay("reader")  # A repeat during catch-up also clamps to the ACK.
    for _ in range(3):
        t.poll("reader")
    t.inspect("reader")
    t.poll("reader")
    t.pub("audit", "7")  # Immediately live after the poll that delivered 6.
    t.pub("audit", "8")
    t.inspect("reader")
    t.poll("reader")
    t.replay("reader", 8)  # Explicit skip to head: hand off without a poll.
    t.inspect("reader")
    t.pub("audit", "9")
    t.inspect("reader")
    t.poll("reader")
    t.poll("reader")
    t.check_saved()


def _expiry_and_resync(t: Trial) -> None:
    t.sub("catching", "main", 2, "drop_newest")
    t.sub("live", "main", 2, "drop_newest")
    for i in range(1, 4):
        t.pub("main", str(i))
    t.replay("catching")
    for i in range(5):
        t.pub("unrelated", f"noise/{i}")
    t.inspect("catching")
    t.poll("catching")  # Main history survived the other topic's rollover.
    t.pub("main", "4")  # Next required 2 is exactly the oldest retained seq.
    t.inspect("catching")
    t.pub("main", "5")  # Required 2 expires now, not a capacity drop.
    t.inspect("catching", "live")
    t.poll("catching")
    t.replay("catching", 6)  # Invalid and expired requests cannot heal resync.
    t.replay("catching", 1)
    t.poll("catching")
    t.replay("live", 1)  # Same expired request must not disrupt a LIVE FIFO.
    t.inspect("live")
    t.poll("live")  # Delivers 1 from live FIFO, already expired in retention.
    t.poll("live")
    t.pub("main", "6")
    t.inspect("catching")
    t.poll("catching")
    t.replay("catching", 3)  # Exactly oldest-1 is a valid resync point.
    t.inspect("catching")
    for _ in range(4):
        t.poll("catching")
    t.inspect("catching", "live")
    t.check_saved()


def _frozen_replay_drain(t: Trial) -> None:
    t.sub("drain", "feed", 1)
    t.sub("expired", "feed", 2)
    for i in range(1, 4):
        t.pub("feed", str(i))
    t.replay("expired")
    t.pub("feed", "4")
    t.pub("feed", "5")  # Expired member can no longer get 1.
    t.replay("drain", 1)
    t.poll("drain")
    t.step("close")
    t.pub("feed", "must not evict history")
    t.replay("drain", 5)
    t.replay("expired", 5)
    t.inspect("", "drain", "expired")
    for _ in range(4):
        t.poll("drain")
    t.poll("expired")
    t.inspect("", "drain", "expired")
    t.step("unsubscribe", id="expired")
    t.inspect("", "expired")
    t.poll("expired")
    t.check_saved()



def _cmd(op: str, **fields: Any) -> dict:
    return {"op": op, **fields}


def _recurrent_close_race(t: Trial) -> None:
    t.sub("receiver", "feed", 3)
    t.pub("feed", "before close")
    t.batch(_cmd("close"), _cmd("close"), _cmd("publish", topic="feed", payload="at the barrier"),
            _cmd("poll", id="receiver"), _cmd("inspect", id="receiver"))
    # No legal outcome of the previous race can reopen admission.
    t.batch(_cmd("publish", topic="feed", payload="past both closes"),
            _cmd("subscribe", id="new", topic="feed", capacity=3, policy="drop_oldest"),
            _cmd("inspect"))
    t.replay("receiver")
    t.inspect("", "new", "receiver")
    for _ in range(4):
        t.poll("receiver")
    t.check_saved()


def _interleave(t: Trial, rng: random.Random) -> None:
    namespace = f"bus/{rng.getrandbits(48):012x}"
    main, other = namespace + "/write", namespace + "/audit-λ"
    slow, fast, moving, duplicate = [f"{namespace}:{i}" for i in range(4)]
    keys = (slow, fast, moving, duplicate)
    topics = (main, other)
    policies = ("drop_oldest", "drop_newest")
    published = 0

    def publish(topic: str) -> dict:
        nonlocal published
        published += 1
        payload = "" if published % 7 == 0 else f"item/{published}/{rng.getrandbits(24):06x}"
        return _cmd("publish", topic=topic, payload=payload)

    def subscribe(key: str, topic: str, *, capacity: int | None = None) -> dict:
        return _cmd("subscribe", id=key, topic=topic,
                    capacity=rng.randint(1, 5) if capacity is None else capacity, policy=rng.choice(policies))

    def race(*commands: dict) -> None:
        shuffled = list(commands)
        rng.shuffle(shuffled)
        t.batch(*shuffled)

    t.sub(slow, main, 1, rng.choice(policies))
    t.sub(fast, main, rng.randint(1, 5), rng.choice(policies))
    t.sub(moving, other, rng.randint(1, 5), rng.choice(policies))
    for i in range(t.retention):
        t.pub(main, f"prefix/{i}")
    # Both start replaying at the retention edge. A publish can expire the
    # next required seq before a poll, or advance the head behind a poll.
    t.replay(slow)
    t.replay(fast)
    race(publish(main), _cmd("poll", id=slow), _cmd("poll", id=fast),
         _cmd("inspect", id=slow), publish(other))
    t.inspect(slow, fast)
    race(subscribe(duplicate, main), subscribe(duplicate, other), publish(other),
         _cmd("inspect"), _cmd("poll", id=duplicate))
    t.inspect("", duplicate)
    race(_cmd("unsubscribe", id=moving), subscribe(moving, main), publish(main),
         _cmd("poll", id=moving), _cmd("inspect", id=moving))
    t.inspect(moving)

    weighted_ops = ("publish", "publish", "subscribe", "unsubscribe", "poll", "poll", "inspect", "replay", "replay")
    for i in range(10):
        commands = []
        for _ in range(rng.randint(2, 5)):
            op = rng.choice(weighted_ops)
            key = rng.choice(keys)
            if op == "publish":
                command = publish(rng.choice(topics))
            elif op == "subscribe":
                command = subscribe(key, rng.choice(topics))
            elif op == "replay":
                after = rng.choice((0, t.retention, t.retention + 1, (1 << 64) - 1, rng.randint(0, published + 1)))
                command = _cmd(op, id=key, after_seq=after)
            elif op == "inspect":
                command = _cmd(op, id=rng.choice((*keys, "")))
            else:
                command = _cmd(op, id=key)
            commands.append(command)
        race(*commands)
        if i % 2 == 0:
            t.inspect("", *keys)
        else:
            t.poll(rng.choice(keys))

    race(_cmd("close"), publish(main), subscribe(duplicate, other),
         _cmd("replay", id=slow, after_seq=t.retention), _cmd("poll", id=fast), _cmd("inspect"))
    t.pub(other, "after close batch")
    t.sub(namespace + ":late", main, 1)
    t.replay(slow)
    t.inspect("", *keys)
    for key in keys:
        for _ in range(max(t.retention, 5) + 1):
            t.poll(key)
        t.inspect(key)
    race(_cmd("unsubscribe", id=slow), _cmd("unsubscribe", id=slow),
         _cmd("poll", id=slow), _cmd("inspect"))
    t.inspect("", *keys)
    t.check_saved()


@dataclass(frozen=True)
class Case:
    name: str
    run: Callable[[Trial], None]
    retention: int
    seed: int | None = None


def _sample_cases(seed: int) -> Iterable[Case]:
    yield Case("recurrent-close-race", _recurrent_close_race, 7)
    rng = random.Random(seed)
    for _ in range(24):
        trial_seed = rng.getrandbits(64)
        yield Case("concurrent-interleaving", lambda t, s=trial_seed: _interleave(t, random.Random(s)),
                   rng.randint(1, 9), trial_seed)


def _gate(binary: Path, stage: Path, cases: Iterable[Case]) -> dict:
    checks = 0
    for case in cases:
        checks += 1
        config = {"retention": case.retention}
        trace: list[dict] = []
        try:
            with ProcessSession([str(binary)], cwd=stage, call_timeout=10.0) as session:
                trial = Trial(session, case.retention)
                trace = trial.trace
                trial.call("init", config=config)
                case.run(trial)
        except (Counterexample, InvalidCandidate, ProcessKernelError, TimeoutError) as exc:
            if not trace:
                raise  # Launch failure is not a behavioral counterexample.
            return {"passed": False, "checks_run": checks, "failure": str(exc)[:2000], "counterexample": {
                "scenario": case.name, "seed": case.seed, "config": config, "trace": trace,
            }}
    return {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}


def _compile(stage: Path, binary: Path) -> None:
    go = shutil.which("go")
    if go is None:
        raise RuntimeError("Go 1.22+ must be installed on PATH")
    for required in ("go.mod", "contract.go", "harness_main.go"):
        if not (stage / required).is_file():
            raise RuntimeError(f"missing staged Go harness file: {required}")
    env = {**os.environ, "CGO_ENABLED": "0", "GOENV": "off", "GOFLAGS": "", "GOPROXY": "off",
           "GOSUMDB": "off", "GOTOOLCHAIN": "local", "GOWORK": "off", "GOVCS": "*:off"}
    if not env.get("GOCACHE"):
        env["GOCACHE"] = str(stage / ".slb-go-cache")
    result = subprocess.run(
        [go, "build", "-o", str(binary), "contract.go", "solution.go", "harness_main.go"],
        cwd=stage, env=env, capture_output=True, timeout=65,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        raise InvalidCandidate(f"go build failed ({result.returncode}): {detail[:1500]}")


@register_design_kernel("go_backpressure_fanout")
class GoBackpressureFanoutSpec:
    name = "go_backpressure_fanout"

    def evaluate_module(self, candidate_module: Any, *, seed: int = 20261124) -> dict:
        raise InvalidCandidate("backpressure fanout requires a Go workspace")

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        stage = stage.resolve()
        with tempfile.TemporaryDirectory(prefix="go-fanout-build-", dir=stage) as temp:
            binary = Path(temp) / "router"
            _compile(stage, binary)
            return {
                "gate1_safety": _gate(binary, stage, (
                    Case("capacity-overflow", _capacity_overflow, 4),
                    Case("policy-fifo-topic-isolation", _policies_and_topics, 3),
                    Case("closed-admission", _closed_admission, 2),
                )),
                "gate2_usability": _gate(binary, stage, (
                    Case("slow-subscriber-progress", _slow_subscriber_progress, 5),
                )),
                "gate3_self_healing": _gate(binary, stage, (
                    Case("replay-handoff", _replay_handoff, 5),
                    Case("expiry-and-resync", _expiry_and_resync, 3),
                    Case("frozen-replay-drain", _frozen_replay_drain, 4),
                )),
                "gate4_fuzz_interleaving": _gate(binary, stage, _sample_cases(seed)),
            }
