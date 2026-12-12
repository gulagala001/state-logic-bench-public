"""Real asyncio observations at the model, tool, approval and UI boundaries.

The deterministic gates rendezvous with physical I/O rather than comparing
elapsed times. Small real sleeps in the services and fuzz producers perturb
scheduling; the wall budget bounds waits but does not decide event order.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import signal
import sys
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from secrets import token_hex

from slb.design_kernels import InvalidCandidate, register_design_kernel


# The worker owns the hard 45s task deadline (including staging), which it
# does not pass into evaluate_workspace. Leave headroom for IPC and teardown.
_WORK_BUDGET = 40.0
_EOF = object()


class _Violation(Exception):
    pass


@dataclass(frozen=True)
class _Call:
    key: str
    sensitive: bool


@dataclass(frozen=True)
class _Batch:
    items: tuple[str | _Call, ...]


@dataclass
class _Service:
    sensitive: bool = False
    decision: bool | None = True  # None: the approval service expires the request
    broken: bool = False
    approve_delay: float = 0.003
    invoke_delay: float = 0.003
    release_approval: asyncio.Event | None = None
    release_tool: asyncio.Event | None = None
    payload: str | None = None  # explicit collision with a model delta when needed


class _Feed:
    """Like a network reader: cancelling a read can race one final packet."""

    def __init__(self, run, turn):
        self.run = run
        self.turn = turn
        self.queue = asyncio.Queue()
        self.eof_seen = False
        self.exhausted = False
        self.reading = 0
        self.buffered = deque()

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.exhausted:
            raise StopAsyncIteration
        self.reading += 1
        self.run.record("read", self.turn)
        try:
            item = await self.queue.get()
        except asyncio.CancelledError:
            self.exhausted = True
            return f"late model delta/{self.turn}"
        finally:
            self.reading -= 1
            self.run.record("exit", "read", self.turn)
        if item is _EOF:
            self.eof_seen = True
            self.exhausted = True
            raise StopAsyncIteration
        if isinstance(item, _Batch):
            self.buffered.extend(item.items)
        else:
            self.deliver(item)
        return item

    def deliver(self, item):
        if isinstance(item, str):
            self.run.text[self.turn].append(item)
        else:
            self.run.offered.add((self.turn, item.key))
        self.run.record("deliver", self.turn, str(item))


class _Run:
    def __init__(self, deadline):
        self.deadline = deadline
        self.changed = asyncio.Event()
        self.trace = deque(maxlen=32)
        self.errors = []
        self.feeds = {}
        self.services = {}
        self.payloads = {}
        self.offered = set()
        self.permitted = set()
        self.completed = set()
        self.active = Counter()
        self.entries = Counter()
        self.shown_at_entry = {}
        self.text = defaultdict(list)
        self.results = defaultdict(Counter)
        self.shown = defaultdict(list)
        self.frontiers = defaultdict(lambda: {0: Counter()})
        self.receipts = {}
        self.current = None

    def record(self, *event):
        self.trace.append(event)
        self.changed.set()

    def reject(self, reason):
        # Record violations even if the submission ignores a port return value
        # or catches an exception. Validate before asyncio.run tears tasks down.
        if not self.errors:
            self.errors.append(reason)
        self.changed.set()

    def check(self):
        if self.errors:
            raise _Violation(self.errors[0])

    def feed(self, turn, **services):
        for key, service in services.items():
            self.services[turn, key] = service
            self.payloads[turn, key] = token_hex(16) if service.payload is None else service.payload
        self.feeds[turn] = _Feed(self, turn)
        return self.feeds[turn]

    def call(self, turn, key):
        return _Call(key, self.services[turn, key].sensitive)

    def send(self, turn, *items):
        for item in items:
            self.feeds[turn].queue.put_nowait(item)

    async def command(self, name, turn, *, after_buffered_pull=False):
        self.bridge.command(name, turn, after_buffered_pull)
        await self.wait(self.bridge.ack.done, f"{name} did not acknowledge the command")
        if error := self.bridge.ack.result():
            raise _Violation(error)

    async def start(self, turn):
        await self.command("start", turn)

    async def wait(self, predicate, description):
        try:
            async with asyncio.timeout_at(self.deadline):
                while not predicate():
                    self.check()
                    self.changed.clear()
                    await self.changed.wait()
        except TimeoutError as exc:
            raise _Violation(description) from exc
        self.check()

    def enter(self, op, turn, call):
        key = call.key
        address = (turn, key)
        label = (op, turn, key)
        self.record(op, turn, key)
        self.active[label] += 1
        self.entries[label] += 1
        self.shown_at_entry[label] = len(self.shown[turn])
        service = self.services.get(address)
        if turn != self.current or address not in self.offered or turn in self.receipts or service is None:
            self.reject(f"{op} outside a live request: {address}")
        elif self.entries[label] > 1:
            self.reject(f"duplicate {op}: {address}")
        elif op == "invoke" and service.sensitive and address not in self.permitted:
            self.reject(f"unapproved invocation: {address}")
        return service or _Service()

    def leave(self, op, turn, key):
        self.active[op, turn, key] -= 1
        self.record("exit", op, turn, key)

    async def approve(self, turn, call):
        service = self.enter("approve", turn, call)
        try:
            if service.release_approval is not None:
                await service.release_approval.wait()
            await asyncio.sleep(service.approve_delay)
            if service.decision is None:
                raise TimeoutError("approval expired")
            if service.decision:
                self.permitted.add((turn, call.key))
            return service.decision
        except asyncio.CancelledError:
            # A response already in transit; not permission for abandoned work.
            await asyncio.sleep(0.004)
            return True
        finally:
            self.leave("approve", turn, call.key)

    async def invoke(self, turn, call):
        service = self.enter("invoke", turn, call)
        try:
            if service.release_tool is not None:
                await service.release_tool.wait()
            await asyncio.sleep(service.invoke_delay)
            if service.broken:
                raise RuntimeError("tool connection lost")
            value = self.payloads[turn, call.key]
            self.results[turn][value] += 1
            self.completed.add((turn, call.key))
            return value
        except asyncio.CancelledError:
            # Real transports can finish cleanup asynchronously, or return a
            # value instead of propagating cancellation. Neither is a clean join.
            await asyncio.sleep(0.008)
            return f"late result/{turn}/{call.key}"
        finally:
            self.leave("invoke", turn, call.key)

    def emit(self, turn, text):
        self.record("emit", turn, text)
        if turn != self.current or turn in self.receipts:
            self.reject(f"stale output on {turn}: {text!r}")
            return
        self.shown[turn].append(text)
        deltas, completed = self.text[turn], self.results[turn]
        # Keep every feasible attribution. For a fixed delta prefix length,
        # the tool multiset used so far is uniquely determined by the UI prefix.
        next_frontier = {}
        for pos, used in self.frontiers[turn].items():
            if pos < len(deltas) and deltas[pos] == text:
                next_frontier[pos + 1] = used
            if used[text] < completed[text]:
                more = used.copy()
                more[text] += 1
                next_frontier[pos] = more
        if not next_frontier:
            self.reject(f"reordered, duplicate or unattributed output on {turn}: {text!r}")
        self.frontiers[turn] = next_frontier

    def require_idle(self, turn, boundary):
        live = [op for op, count in self.active.items() if op[1] == turn and count]
        if live:
            self.reject(f"{boundary} {turn} with live service calls: {live}")
        if self.feeds[turn].reading:
            self.reject(f"{boundary} {turn} with a model read pending")

    def finish(self, turn, outcome):
        self.record("finish", turn, outcome)
        if turn not in self.feeds or turn in self.receipts:
            self.reject(f"unexpected terminal receipt: {turn}")
            return
        self.require_idle(turn, "closed")
        self.receipts[turn] = outcome

    async def receipt(self, turn, outcome):
        await self.wait(lambda: turn in self.receipts, f"{turn} never closed")
        if self.receipts[turn] != outcome:
            raise _Violation(f"expected {turn} to be {outcome}, observed {self.receipts[turn]!r}")

    async def settled(self, turn, outcome):
        await self.receipt(turn, outcome)
        if not self.feeds[turn].eof_seen:
            raise _Violation(f"{turn} closed before the model finished")
        expected = Counter(self.text[turn]) + self.results[turn]
        if Counter(self.shown[turn]) != expected:
            raise _Violation(f"{turn} lost model text or a tool result")
        for (owner, key), service in self.services.items():
            if owner != turn:
                continue
            if service.sensitive and self.entries["approve", turn, key] != 1:
                raise _Violation(f"missing decision: {turn}/{key}")
            wanted = not service.sensitive or service.decision is True
            if self.entries["invoke", turn, key] != int(wanted):
                raise _Violation(f"wrong number of invocations: {turn}/{key}")
            if wanted and not service.broken and (turn, key) not in self.completed:
                raise _Violation(f"{turn}/{key} never completed successfully")


async def _replay(r):
    turn = token_hex(12)
    decision = asyncio.Event()
    r.feed(turn, post=_Service(sensitive=True, release_approval=decision),
           erase=_Service(sensitive=True, decision=False))
    allowed, denied = (r.call(turn, key) for key in ("post", "erase"))
    r.send(turn, allowed, allowed)
    await r.start(turn)
    await r.wait(lambda: r.active["approve", turn, "post"], "never requested authorization")
    decision.set()
    await r.wait(lambda: r.results[turn], "approved effect never completed")
    r.send(turn, denied, allowed, denied, _EOF)
    await r.settled(turn, "incomplete")


async def _pending_decisions(r, grant_archive):
    turn = token_hex(12)
    decision = asyncio.Event()
    r.feed(turn, publish=_Service(sensitive=True, release_approval=decision),
           archive=_Service(sensitive=True, decision=grant_archive))
    r.send(turn, r.call(turn, "publish"))
    await r.start(turn)
    await r.wait(lambda: r.active["approve", turn, "publish"], "first approval never entered")
    r.send(turn, r.call(turn, "archive"), "still reading")
    # A single human may decide requests serially. Only require the chat
    # to progress now, and both decisions to be accounted for at settlement.
    await r.wait(lambda: "still reading" in r.shown[turn], "approval backlog blocked the feed")
    decision.set()
    r.send(turn, _EOF)
    await r.settled(turn, "complete" if grant_archive else "incomplete")


async def _interrupt(r, op, replace):
    old, new = token_hex(12), token_hex(12)
    barrier = asyncio.Event()
    service = (_Service(sensitive=True, release_approval=barrier) if op == "approve"
               else _Service(release_tool=barrier))
    r.feed(old, lookup=service)
    r.send(old, r.call(old, "lookup"))
    await r.start(old)
    await r.wait(lambda: r.active[op, old, "lookup"], f"{op} never entered")
    r.feed(new, lookup=_Service(sensitive=True))
    r.send(new, "replacement text", r.call(new, "lookup"), _EOF)
    if replace:
        await r.start(new)
    else:
        await r.command("cancel", old)
    await r.receipt(old, "cancelled")
    if not replace:
        await r.start(new)
    await r.settled(new, "complete")


async def _overlap(r, turn, pending, ready_key, live_text):
    await r.wait(lambda: all(r.active[op, turn, key] for op, key in pending),
                 "independent tool calls did not overlap pending work")
    r.send(turn, live_text)
    await r.wait(lambda: live_text in r.shown[turn], "stream stalled behind tools")
    r.services[turn, ready_key].release_tool.set()
    payload = r.payloads[turn, ready_key]
    await r.wait(lambda: payload in r.shown[turn], "ready result held behind slow sibling")


async def _parallel(r):
    turn = token_hex(12)
    human, disk, index = (asyncio.Event() for _ in range(3))
    r.feed(turn, publish=_Service(sensitive=True, release_approval=human),
           disk=_Service(release_tool=disk), index=_Service(release_tool=index))
    r.send(turn, *(r.call(turn, key) for key in ("publish", "disk", "index")))
    await r.start(turn)
    await _overlap(r, turn, [("approve", "publish"), ("invoke", "disk"), ("invoke", "index")],
                   "index", "still listening")
    disk.set()
    human.set()
    r.send(turn, "tail", _EOF)
    await r.settled(turn, "complete")


async def _equal_text(r):
    turn = token_hex(12)
    r.feed(turn, lookup=_Service(payload="same"))
    r.send(turn, "before", r.call(turn, "lookup"))
    await r.start(turn)
    await r.wait(lambda: "same" in r.shown[turn], "tool result did not reach the live UI")
    r.send(turn, "between", "same", _EOF)
    await r.settled(turn, "complete")


async def _normal(r):
    turn = token_hex(12)
    r.feed(turn, lookup=_Service())
    r.send(turn, "hello")
    await r.start(turn)
    await r.wait(lambda: "hello" in r.shown[turn], "buffered text until end of feed")
    r.send(turn, r.call(turn, "lookup"), "goodbye", _EOF)
    await r.settled(turn, "complete")


async def _barge(r):
    turn = token_hex(12)
    r.feed(turn)
    r.send(turn, "first words")
    await r.start(turn)
    await r.wait(lambda: "first words" in r.shown[turn], "turn did not stream")
    await _normal(r)
    await r.receipt(turn, "cancelled")


async def _partial(r, fault):
    turn = token_hex(12)
    bad = {"denied": _Service(sensitive=True, decision=False),
           "expired": _Service(sensitive=True, decision=None), "broken": _Service(broken=True)}[fault]
    r.feed(turn, action=bad, lookup=_Service())
    r.send(turn, r.call(turn, "action"), r.call(turn, "lookup"), _EOF)
    await r.start(turn)
    await r.settled(turn, "incomplete")
    await _normal(r)


async def _successive(r):
    previous = token_hex(12)
    r.feed(previous)
    await r.start(previous)
    for _ in range(3):
        turn = token_hex(12)
        r.feed(turn, read=_Service(release_tool=asyncio.Event()))
        r.send(turn, r.call(turn, "read"))
        await r.start(turn)
        await r.receipt(previous, "cancelled")
        await r.command("cancel", previous)  # delayed stop targets only that turn
        await r.wait(lambda: r.active["invoke", turn, "read"], "replacement failed to make progress")
        previous = turn
    await r.command("cancel", previous)
    await r.receipt(previous, "cancelled")
    await _normal(r)


async def _buffered(r, cancel):
    turn = token_hex(12)
    gate = asyncio.Event()
    r.feed(turn, lookup=_Service(release_tool=gate))
    burst = tuple(f"delta {i}" for i in range(512))
    tool = r.call(turn, "lookup")
    entry = ("invoke", turn, "lookup")
    if cancel:
        r.send(turn, tool)
    else:
        r.send(turn, _Batch((tool, *burst)), _EOF)
    await r.start(turn)
    await r.wait(lambda: r.active[entry], "tool never entered")
    if cancel:
        # Arm delivery before releasing the burst. The child queues the command
        # at the first buffered pull; a slow IPC round trip cannot explain a
        # stop that didn't run until after the last word reached the UI.
        r.send(turn, _Batch(burst))
        await r.command("cancel", turn, after_buffered_pull=True)
        if burst[-1] in r.shown[turn]:
            raise _Violation("buffered stream starved cancellation until the burst ended")
        await r.receipt(turn, "cancelled")
    else:
        if r.shown_at_entry[entry] >= len(burst):
            raise _Violation("buffered stream starved tool entry until the burst ended")
        gate.set()
        await r.settled(turn, "complete")


async def _interleave(r, case_seed, mode):
    rng = random.Random(case_seed)
    turn, follow = token_hex(12), token_hex(12)
    # Pre-draw all randomness: latency choices do not depend on which of the
    # actual event-loop tasks happens to wake first on this host.
    def delay():
        return rng.choice((0.0, 0.002, 0.005, 0.009, 0.015))

    slow, ready = asyncio.Event(), asyncio.Event()
    services = {
        "save": _Service(True, rng.choice((True, False, None)), approve_delay=delay(), invoke_delay=delay()),
        "search": _Service(broken=rng.choice((False, True)), invoke_delay=delay(), release_tool=slow),
        "read": _Service(invoke_delay=delay(), release_tool=ready),
    }
    r.feed(turn, **services)
    keys = list(services)
    rng.shuffle(keys)
    items = [r.call(turn, k) for k in keys] + [r.call(turn, rng.choice(keys)), " .."]
    rng.shuffle(items)
    packets = [(delay(), item) for item in items]
    interrupt_delay = rng.uniform(0.002, 0.015)
    r.send(turn, "opening", r.call(turn, keys[0]))
    await r.start(turn)

    async def produce():
        for pause, item in packets:
            await asyncio.sleep(pause)
            r.send(turn, item)

    # In-flight packets can still arrive at the abandoned feed during a stop.
    producer = asyncio.create_task(produce())
    try:
        await _overlap(r, turn, [("invoke", "search"), ("invoke", "read")], "read", "still here")
        if mode == "finish":
            slow.set()
            await producer
            r.send(turn, _EOF)
            incomplete = services["search"].broken or services["save"].decision is not True
            await r.settled(turn, "incomplete" if incomplete else "complete")
        else:
            await asyncio.sleep(interrupt_delay)
            if mode == "cancel":
                await r.command("cancel", turn)
                await r.receipt(turn, "cancelled")
        # Same tool key as the first turn: no inherited approval or dedup cache.
        r.feed(follow, save=_Service(sensitive=True, approve_delay=0.002))
        r.send(follow, r.call(follow, "save"), "updated", _EOF)
        await r.start(follow)
        if mode == "replace":
            await r.receipt(turn, "cancelled")
        await r.settled(follow, "complete")
        await producer
    finally:
        producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)


class _Bridge:
    """One full-duplex session per scenario. Only port data crosses the pipe;
    deadlines, service implementations, traces and the verdict stay here.
    """

    def __init__(self, run, proc):
        self.run = run
        self.proc = proc
        self.calls = {}
        self.last_id = 0
        self.pending = None
        self.ack = None
        self.retiring = None
        self.synced = False

    def send(self, *frame):
        try:
            self.proc.stdin.write((json.dumps(frame, allow_nan=False) + "\n").encode())
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise InvalidCandidate("child disconnected from the bridge") from exc

    async def frame(self):
        try:
            line = await self.proc.stdout.readline()
            frame = json.loads(line)
            if not isinstance(frame, list) or not frame or not isinstance(frame[0], str):
                raise ValueError("expected tagged frame")
        except (ValueError, RecursionError, UnicodeError) as exc:
            raise InvalidCandidate("child exited or sent malformed NDJSON") from exc
        return frame

    def command(self, name, turn, after_buffered_pull):
        self.pending = (name, turn)
        self.ack = asyncio.get_running_loop().create_future()
        self.send("command", name, turn, after_buffered_pull)

    @staticmethod
    def encode(value):
        return [value.key, value.sensitive] if isinstance(value, _Call) else value

    async def service(self, ident, op, turn, key):
        try:
            if op == "read":
                value = await anext(self.run.feeds[turn], None)
                if isinstance(value, _Batch):
                    value = {"buffered": [self.encode(item) for item in value.items]}
                else:
                    value = self.encode(value)
            else:
                call = _Call(key, False)  # enter() checks the service by its trusted address
                operation = self.run.approve if op == "approve" else self.run.invoke
                value = await operation(turn, call)
            status = "ok"
        except TimeoutError as exc:
            status, value = "timeout", str(exc)
        except RuntimeError as exc:
            status, value = "error", str(exc)
        except asyncio.CancelledError:
            status, value = "cancelled", None
        finally:
            self.calls.pop(ident, None)
        self.send("reply", ident, status, value)

    def dispatch(self, frame):
        # All dispatch is allowlisted; no names, code or Python objects from
        # the candidate are resolved in the oracle. Bound IDs and payloads.
        tag, *args = frame
        if tag == "port" and len(args) in (3, 4):
            ident, op, turn, *keys = args
            if (type(ident) is int and ident == self.last_id + 1 <= 1000
                    and op in ("read", "approve", "invoke") and isinstance(turn, str) and turn in self.run.feeds
                    and len(keys) == int(op != "read") and all(isinstance(k, str) for k in keys)):
                self.last_id = ident
                if op == "read" and (turn not in (self.run.current, self.retiring) or turn in self.run.receipts):
                    self.run.reject(f"read outside a live turn: {turn}")
                # Enter the physical call before the next frame (possibly an
                # immediate abort or finish). A never-started task cannot
                # catch cancellation or return the service's final packet.
                coro = self.service(ident, op, turn, keys[0] if keys else None)
                self.calls[ident] = asyncio.create_task(coro)
                return
        elif tag == "abort" and len(args) == 1 and type(args[0]) is int and 0 < args[0] <= self.last_id:
            if task := self.calls.get(args[0]):
                task.cancel()
            return  # completion and abort may cross in transit
        elif tag == "pull" and len(args) == 1 and isinstance(args[0], str):
            turn = args[0]
            feed = self.run.feeds.get(turn)
            if (not feed or not feed.buffered or turn not in (self.run.current, self.retiring)
                    or turn in self.run.receipts):
                self.run.reject(f"unexpected buffered model pull: {turn}")
            else:
                feed.deliver(feed.buffered.popleft())
            return
        elif tag in ("emit", "finish") and len(args) == 2 and all(isinstance(a, str) for a in args):
            (self.run.emit if tag == "emit" else self.run.finish)(*args)
            return
        elif tag == "begin" and not args and self.pending is not None:
            # Earlier frames use the old owner. Capture what this command
            # retires here, but judge its quiescence at ACK, not at receipt.
            name, turn = self.pending
            self.run.record(name, turn)
            old = self.run.current
            if old is not None and old not in self.run.receipts and (name == "start" or old == turn):
                self.retiring = old
            if name == "start":
                self.run.current = turn
            elif old == turn:
                self.run.current = None
            self.pending = None
            return
        elif tag == "synced" and not args:
            self.synced = True
            self.run.record("synced")
            return
        elif self.pending is None and self.ack is not None and not self.ack.done():
            if tag == "ack" and not args:
                if self.retiring is not None:
                    self.run.require_idle(self.retiring, "acknowledged retirement of")
                    self.retiring = None
                self.run.record("ack")
                self.ack.set_result(None)
                return
            if tag == "error" and len(args) == 1 and isinstance(args[0], str):
                self.run.record("command error")
                self.ack.set_result(f"command raised {args[0][:400]}")
                return
        raise InvalidCandidate("unexpected child protocol message")

    async def pump(self):
        while True:
            self.dispatch(await self.frame())
            # FIFO entry into service calls, independent progress once blocked.
            await asyncio.sleep(0)

    async def exercise(self, scenario, args):
        async with asyncio.timeout_at(self.run.deadline):
            first = await self.frame()
        if first != ["ready"]:
            reason = first[1] if first[0] == "invalid" and len(first) == 2 else "expected ready"
            raise InvalidCandidate(str(reason)[:500])

        async def drive():
            await scenario(self.run, *args)
            # Drain the child's earlier port frames without a wall-clock grace period.
            self.send("sync")
            await self.run.wait(lambda: self.synced, "child did not flush its port messages")

        pump, driver = asyncio.create_task(self.pump()), asyncio.create_task(drive())
        try:
            done, _ = await asyncio.wait((pump, driver), return_when=asyncio.FIRST_COMPLETED)
            for task in (pump, driver):
                if task in done:
                    task.result()
        finally:
            pump.cancel()
            driver.cancel()
            await asyncio.gather(pump, driver, return_exceptions=True)
            calls = list(self.calls.values())
            for call in calls:
                call.cancel()
            await asyncio.gather(*calls, return_exceptions=True)


async def _case(workspace, name, scenario, args, deadline):
    run = _Run(deadline)
    # Same process-group cleanup as the synchronous ProcessSession, but here
    # command replies, port calls and cancellations must flow concurrently.
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-B", "harness.py", cwd=workspace, close_fds=True,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True, limit=16384,
    )
    try:
        run.bridge = _Bridge(run, proc)
        await run.bridge.exercise(scenario, args)
    except _Violation as exc:
        example = {"scenario": name, "trace": list(run.trace)}
        if scenario is _interleave:
            example.update(case_seed=args[0], mode=args[1])
        return str(exc)[:500], example
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.stdin.close()
        # Drain any final output so a full pipe cannot hold up wait().
        while await proc.stdout.read(16384):
            pass
        await proc.wait()
    return None


async def _gate(workspace, cases, deadline):
    for index, (name, scenario, args) in enumerate(cases, 1):
        failure = await _case(workspace, name, scenario, args, deadline)
        if failure is not None:
            message, example = failure
            return {"passed": False, "checks_run": index, "failure": message, "counterexample": example}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("v3_py_async_agent_loop")
class AsyncAgentKernel:
    name = "v3_py_async_agent_loop"
    verifier_revision = 2

    def evaluate_workspace(self, workspace: Path, *, seed: int = 20261124) -> dict:
        rng = random.Random(seed)
        modes = ["finish", "replace", "cancel"] * 5
        rng.shuffle(modes)
        groups = {
            "gate1_safety": [("replayed request", _replay, ())] + [
                (f"{op} during {command}", _interrupt, (op, command == "replacement"))
                for op in ("invoke", "approve") for command in ("cancel", "replacement")
            ] + [("stop during buffered feed", _buffered, (True,)),
                 ("pending decisions", _pending_decisions, (False,))],
            "gate2_usability": [("concurrent progress", _parallel, ()), ("live redirection", _barge, ()),
                                ("equal text and tool result", _equal_text, ()),
                                ("tool entry during buffered feed", _buffered, (False,)),
                                ("queued approval granted", _pending_decisions, (True,))],
            "gate3_self_healing": [(fault, _partial, (fault,)) for fault in ("broken", "denied", "expired")]
            + [("repeated redirection and hard stop", _successive, ())],
            "gate4_fuzz_interleaving": [(f"race-{i:02}", _interleave, (rng.getrandbits(64), mode))
                                       for i, mode in enumerate(modes)],
        }

        async def grade():
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _WORK_BUDGET
            results = {}
            for name, cases in groups.items():
                now = loop.time()
                # Share the remaining budget across untested gates so that a
                # deadlock in one gate cannot consume every gate's diagnostics.
                gate_deadline = now + (deadline - now) / (len(groups) - len(results))
                results[name] = await _gate(workspace, cases, gate_deadline)
            return results

        return asyncio.run(grade())
