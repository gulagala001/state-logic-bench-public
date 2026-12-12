"""Black-box download probes: user intent, physical streams, and temporary bytes.

The physical demands come from desktop/CLI downloaders: aria2 documents partial
continuation and a cap on parallel files, and aria2#2408 reports a connection
failure where a large transfer resumed manually but automatic retry failed.
https://github.com/aria2/aria2/issues/2408
"""

from __future__ import annotations

import inspect
import random
from collections import deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from types import SimpleNamespace

from . import InvalidCandidate, register_design_kernel


class _Violation(Exception):
    pass


def _require(condition, message):
    if not condition:
        raise _Violation(message)


@dataclass
class _File:
    size: int
    resumable: bool
    durable: int = 0
    held: bool = False
    outcome: str | None = None


class _World:
    """Independent ledger, tracking only the outside world, not what should be scheduled."""

    def __init__(self, run, capacity, disk):
        self.run = run
        self.online = True
        self.capacity = capacity
        self.disk = disk
        self.live = {}  # stream ID -> file ID
        self.history = {}
        self.files = {}
        # Candidate sees only the public ports, not the oracle registries.
        # This is an interface boundary, not a security sandbox.
        self.ports = SimpleNamespace(
            now=lambda: run.time, max_concurrent_streams=capacity, available_disk_bytes=disk,
            start_stream=self.start_stream, stop_stream=self.stop_stream,
            discard_partial=self.discard_partial, emit_status=self.emit_status,
        )

    def partial_bytes(self):
        return sum(f.durable for f in self.files.values() if f.outcome != "completed")

    def committed(self):
        return self.partial_bytes() + sum(
            self.files[d].size - self.files[d].durable for d in self.live.values()
        )

    def start_stream(self, download_id, offset):
        r = self.run
        r.note(f"start({download_id!r}, {offset!r})")
        r.check(len(self.live) < self.capacity, "stream concurrency cap exceeded")
        r.check(self.online, "started a stream while the network was offline")
        r.check(isinstance(download_id, str) and download_id in self.files, "unrequested download")
        f = self.files[download_id]
        r.check(f.outcome is None and not f.held, f"started withdrawn, finished or user-paused file {download_id}")
        r.check(download_id not in self.live.values(), f"duplicate live stream for {download_id}")
        r.check(type(offset) is int and offset == f.durable and (f.resumable or not offset),
                f"wrong start offset for {download_id}: expected durable {f.durable}, got {offset!r}")
        r.check(self.committed() + f.size - f.durable <= self.disk,
                f"started {download_id} without enough scratch space")
        stream = f"stream-{len(self.history) + 1}"
        self.history[stream] = self.live[stream] = download_id
        return stream

    def stop_stream(self, stream_id):
        self.run.note(f"stop({stream_id!r})")
        self.run.check(isinstance(stream_id, str) and stream_id in self.history, "stopped an unknown stream")
        self.live.pop(stream_id, None)

    def discard_partial(self, download_id):
        r = self.run
        r.note(f"discard({download_id!r})")
        r.check(isinstance(download_id, str) and download_id in self.files, "discard for an unknown file")
        f = self.files[download_id]
        r.check(f.outcome != "completed", f"discarded completed output for {download_id}")
        r.check(not f.durable or f.outcome in ("failed", "cancelled") or (
            not f.resumable and download_id not in self.live.values()
        ), f"discarded durable resumable progress for {download_id}")
        f.durable = 0

    def emit_status(self, active, paused, queued, completed, failed, cancelled, progress_bytes, reserved_bytes):
        r = self.run
        reported = {}
        seen = set()
        for key, group in zip(("active", "paused", "queued", "completed", "failed", "cancelled"),
                              (active, paused, queued, completed, failed, cancelled)):
            r.check(isinstance(group, Collection) and not isinstance(group, (str, bytes, Mapping)),
                    f"{key} is not a collection of download IDs")
            r.check(all(isinstance(d, str) and d in self.files for d in group), f"unknown file in {key}")
            names = set(group)
            r.check(len(group) == len(names) and not seen.intersection(names), "duplicate file in status")
            seen.update(names)
            reported[key] = names
        r.check(isinstance(progress_bytes, Mapping), "progress_bytes must map file IDs to byte counts")
        progress = {}
        for d, value in progress_bytes.items():
            r.check(isinstance(d, str) and d in self.files and type(value) is int and value >= 0,
                    "invalid status progress entry")
            r.check(value <= self.files[d].durable, f"reported bytes not on disk for {d} (late or duplicate chunk)")
            if value:
                progress[d] = value
        r.check(type(reserved_bytes) is int and reserved_bytes >= 0, "invalid scratch reservation total")
        r.note(f"status { {k: sorted(v) for k, v in reported.items()} }, "
               f"progress={sorted(progress.items())}, reserved={reserved_bytes}")
        r.status = reported, progress, reserved_bytes


class _Run:
    def __init__(self, contract, capacity, disk):
        self.contract = contract
        self.time = 0.0
        self.trace = deque(maxlen=48)
        self.fault = None
        self.status = None
        self.world = _World(self, capacity, disk)
        self.manager = None
        self.commands = {}

    def note(self, line):
        self.trace.append(f"{self.time:g} {line[:320]}")

    def check(self, condition, message):
        # Catching a rejected physical operation doesn't make the attempt safe.
        if not condition:
            self.fault = self.fault or message
            raise _Violation(self.fault)

    def call(self, fn, *args):
        try:
            value = fn(*args)
        except _Violation:
            raise
        except BaseException as exc:
            raise _Violation(f"{getattr(fn, '__name__', type(fn).__name__)} raised "
                             f"{type(exc).__name__}: {str(exc)[:240]}") from exc
        _require(self.fault is None, self.fault)
        return value

    def tick(self, dt=0.0):
        self.time += dt
        self.call(self.manager.on_clock_tick, self.time)

    def until(self, ready, failure, *, recovery=False):
        # Allow periodic reconciliation and, separately, a retry/backoff policy.
        intervals = (0.25,) * 40 + ((1.0,) * 30 + (5.0,) * 60 if recovery else ())
        for dt in intervals:
            if ready():
                return
            self.tick(dt)
        if not ready():
            raise _Violation(failure() if callable(failure) else failure)

    def send(self, cmd):
        self.note(f"user {cmd.cmd_id} {cmd.kind} {cmd.download_id} {cmd.total_bytes} {cmd.priority}")
        d = cmd.download_id
        files = self.world.files
        if cmd.cmd_id not in self.commands:
            self.commands[cmd.cmd_id] = cmd
            if cmd.kind == "enqueue":
                files.setdefault(d, _File(cmd.total_bytes, cmd.resumable))
            elif d in files and files[d].outcome is None:
                if cmd.kind == "cancel":
                    files[d].outcome = "cancelled"
                else:
                    files[d].held = cmd.kind == "pause"
        self.call(self.manager.on_user_command, cmd)
        return cmd

    def user(self, kind, d, size=0, priority="normal", resumable=True):
        return self.send(self.contract.UserCommand(self.time, f"request-{len(self.commands) + 1}", kind,
                                                   d, size, priority, resumable))

    def environment(self, *, disk=None, online=None):
        assert (disk is None) != (online is None)
        if disk is not None:
            self.world.disk = self.world.ports.available_disk_bytes = disk
            event = self.contract.EnvironmentEvent(self.time, "disk_space_changed", available_disk_bytes=disk)
            self.note(f"disk budget {disk}")
        else:
            self.world.online = online
            event = self.contract.EnvironmentEvent(self.time, "network_changed", network_online=online)
            self.note(f"network online={online}")
        self.call(self.manager.on_environment_event, event)

    def deliver(self, stream, kind, *, n=0, offset=0, error=None, permanent=False):
        self.note(f"transfer {stream} {kind} bytes={n} offset={offset} permanent={permanent}")
        event = self.contract.TransferEvent(self.time, stream, kind, n, offset, error, permanent)
        self.call(self.manager.on_transfer_event, event)

    def live_file(self, stream):
        _require(stream in self.world.live, f"healthy stream {stream} was stopped before its report")
        return self.world.files[self.world.live[stream]]

    def chunk(self, stream, n):
        f = self.live_file(stream)
        offset = f.durable
        assert f.outcome is None and 0 < n <= f.size - offset
        f.durable += n
        self.deliver(stream, "chunk", n=n, offset=offset)

    def late(self, stream, *, offset, n, kind="chunk"):
        assert stream in self.world.history and stream not in self.world.live
        self.deliver(stream, kind, n=n, offset=offset)

    def finish(self, stream):
        f = self.live_file(stream)
        if f.durable < f.size:
            self.chunk(stream, f.size - f.durable)
        self.live_file(stream)
        f.outcome = "completed"
        del self.world.live[stream]
        self.deliver(stream, "completed")

    def error(self, stream, *, permanent=False):
        f = self.live_file(stream)
        del self.world.live[stream]
        if permanent:
            f.outcome = "failed"
        self.deliver(stream, "error", permanent=permanent,
                     error="checksum mismatch" if permanent else "connection reset")

    def current(self, d):
        return next((s for s, name in self.world.live.items() if name == d), None)

    def running(self, d, *, recovery=False):
        self.until(lambda: self.current(d), f"{d} never received a stream" + (
            " after recovery" if recovery else ""), recovery=recovery)
        return self.current(d)

    def full(self):
        self.until(lambda: len(self.world.live) == self.world.capacity,
                   "did not use the available slots for parallel downloads")

    def stopped(self, stream):
        self.until(lambda: stream not in self.world.live, f"{stream} still holds a slot")

    def cleaned(self, d):
        self.until(lambda: self.world.files[d].durable == 0, f"temporary bytes not freed for {d}")

    def snapshot_error(self):
        if self.status is None:
            return "no download status published"
        status, progress, reserved = self.status
        files = self.world.files
        active = set(self.world.live.values())
        if status["active"] != active:
            return "status active files do not match physical streams"
        for state in ("completed", "failed", "cancelled"):
            if status[state] != {d for d, f in files.items() if f.outcome == state}:
                return f"incorrect {state} files in status"
        waiting = {d for d, f in files.items() if f.outcome is None} - active
        if status["paused"] | status["queued"] != waiting:
            return "status does not account for waiting downloads"
        if not {d for d in waiting if files[d].held} <= status["paused"]:
            return "user-paused file not shown as paused"
        if progress != {d: f.durable for d, f in files.items() if f.durable}:
            return "status does not show durable progress"
        if reserved != self.world.committed():
            return f"incorrect scratch reservation: expected {self.world.committed()}, got {reserved}"
        return None

    def snapshot(self):
        self.until(lambda: self.snapshot_error() is None, self.snapshot_error)

    def drain(self, rng=None):
        while any(f.outcome is None for f in self.world.files.values()):
            self.until(lambda: self.world.live, "backlog stalled after resources recovered", recovery=True)
            streams = sorted(self.world.live)
            self.finish(rng.choice(streams) if rng else streams[0])
        self.snapshot()
        _require(not self.world.live and not self.world.committed(), "leaked stream or scratch bytes at settle")


def _burst(r):
    for i in range(7):
        r.user("enqueue", f"media-{i}", 31 + i)
    r.full()
    r.snapshot()
    r.drain()


def _cancel_and_replay(r):
    original = r.user("enqueue", "offline-maps", 80)
    old = r.running("offline-maps")
    r.chunk(old, 50)
    r.send(original)
    r.user("enqueue", "field-guide", 75)
    queued = r.user("enqueue", "old-catalogue", 101)
    r.user("cancel", queued.download_id)
    r.user("cancel", original.download_id)
    r.stopped(old)
    r.cleaned(original.download_id)
    # Two realistic winners: a late buffer write and a terminal report
    # neither warrant changing the outcome of the withdrawn file.
    r.late(old, n=13, offset=50)
    r.late(old, n=0, offset=0, kind="completed")
    r.send(original)
    r.send(queued)
    r.user("resume", original.download_id)
    other = r.running("field-guide")
    r.snapshot()
    r.finish(other)
    r.send(original)
    r.drain()


def _preempt_and_continue(r):
    normal = ("photo-library", "recording")
    for name in normal:
        r.user("enqueue", name, 80)
    original = {d: r.running(d) for d in normal}
    for stream in original.values():
        r.chunk(stream, 19)
    r.snapshot()
    r.user("enqueue", "security-update", 40, "high")
    urgent = r.running("security-update")
    victims = [(d, stream) for d, stream in original.items() if stream not in r.world.live]
    _require(len(victims) == 1, "urgent file did not preempt exactly one normal stream")
    victim, retired = victims[0]
    r.late(retired, n=7, offset=19)
    r.snapshot()
    r.finish(urgent)
    resumed = r.running(victim)
    _require(resumed != retired, "resumed file did not acquire a fresh stream")
    r.late(retired, n=7, offset=19)
    r.snapshot()
    r.drain()


def _user_hold(r):
    r.user("enqueue", "documentary", 85)
    old = r.running("documentary")
    r.chunk(old, 32)
    pause = r.user("pause", "documentary")
    r.stopped(old)
    r.user("enqueue", "subtitles", 12)
    r.finish(r.running("subtitles"))
    r.environment(disk=200)
    r.tick(20)
    _require(not r.current("documentary"), "user-paused download unexpectedly resumed")
    r.snapshot()
    r.user("resume", "documentary")
    resumed = r.running("documentary")
    r.send(pause)
    r.tick(1)
    _require(resumed in r.world.live, "a replayed pause interrupted a resumed download")
    r.drain()


def _drop(r):
    r.user("enqueue", "game-patch", 240)
    r.user("enqueue", "release-notes", 30)
    game, notes = r.running("game-patch"), r.running("release-notes")
    r.chunk(game, 83)
    r.error(game)
    r.finish(notes)  # successful sibling traffic need not wait for a retry
    retry = r.running("game-patch", recovery=True)
    r.late(game, n=8, offset=83)
    r.chunk(retry, 17)
    r.error(retry)
    r.running("game-patch", recovery=True)
    r.drain()


def _offline(r):
    r.user("enqueue", "archive", 93)
    r.user("enqueue", "live-export", 65, resumable=False)
    archive, export = r.running("archive"), r.running("live-export")
    r.chunk(archive, 29)
    r.chunk(export, 25)
    r.environment(online=False)
    r.stopped(archive)
    r.stopped(export)
    r.late(archive, n=8, offset=29)
    r.user("enqueue", "manifest", 16, "high")
    r.tick(10)
    r.snapshot()
    r.environment(online=True)
    r.drain()


def _fatal(r):
    r.user("enqueue", "corrupt-bundle", 70)
    r.user("enqueue", "checksums", 20)
    bundle, checksums = r.running("corrupt-bundle"), r.running("checksums")
    r.chunk(bundle, 70)  # all bytes arrived, but verification still has to succeed
    r.snapshot()
    r.user("enqueue", "replacement", 80)
    r.error(bundle, permanent=True)
    r.cleaned("corrupt-bundle")
    replacement = r.running("replacement")
    _require(checksums in r.world.live, "permanent failure stopped a healthy sibling")
    r.snapshot()
    r.finish(replacement)
    r.drain()


def _disk_pressure(r):
    r.user("enqueue", "photo-archive", 120)
    r.user("enqueue", "trail-guide", 30)
    large, small = r.running("photo-archive"), r.running("trail-guide")
    r.chunk(large, 25)
    r.chunk(small, 4)
    r.user("enqueue", "full-map-pack", 230, "high")
    r.tick(0.25)
    _require(large in r.world.live and small in r.world.live, "oversized request interrupted healthy streams")
    r.user("enqueue", "map-index", 15)
    r.environment(disk=70)
    r.stopped(large)
    index = r.running("map-index")
    r.running("trail-guide")
    r.snapshot()
    r.chunk(index, 8)
    r.environment(disk=20)  # the existing durable bytes alone exceed this reading
    r.until(lambda: not r.world.live, "disk shrink did not release unwritten commitments")
    r.snapshot()
    r.environment(disk=80)
    r.running("map-index", recovery=True)
    r.finish(r.running("trail-guide", recovery=True))
    r.finish(r.running("map-index", recovery=True))
    r.snapshot()
    r.environment(disk=400)
    r.drain()


def _interleave(r, seed):
    rng = random.Random(seed)
    cap = r.world.capacity
    disk = r.world.disk
    labels = rng.sample(range(10000), cap + 5)
    names = [f"asset-{i}" for i in labels]
    normal, backlog, urgent = names[:cap], names[cap:-1], names[-1]
    for name in normal:
        r.user("enqueue", name, rng.randint(50, 100))
    r.full()
    for name in normal:
        r.chunk(r.current(name), rng.randint(5, 20))
    for name in backlog:
        cmd = r.user("enqueue", name, rng.randint(20, 100), resumable=rng.choice((True, False)))
        if rng.getrandbits(1):
            r.send(cmd)
        if rng.getrandbits(1):
            r.tick(rng.choice((0.0, 0.25)))
    old_normal = dict(r.world.live)
    cmd = r.user("enqueue", urgent, rng.randint(30, 90), "high")
    stream = r.running(urgent)
    displaced = sorted(old_normal.keys() - r.world.live.keys())
    _require(displaced, "urgent work did not interrupt saturated normal streams")
    old = rng.choice(displaced)
    r.late(old, n=3, offset=r.world.files[old_normal[old]].durable)
    # Cancel either before the last buffer or before the success report.
    # In both cases a later physical delivery must not roll back the user action.
    size = r.world.files[urgent].size
    offset = rng.randint(3, size - 2) if rng.getrandbits(1) else size
    r.chunk(stream, offset)
    r.user("cancel", urgent)
    r.stopped(stream)
    r.cleaned(urgent)
    if offset < size:
        r.late(stream, n=size - offset, offset=offset)
    r.late(stream, n=0, offset=0, kind="completed")
    r.send(cmd)
    r.full()
    retry_name = rng.choice(sorted(r.world.live.values()))
    dropped = r.current(retry_name)
    file = r.world.files[retry_name]
    r.chunk(dropped, rng.randint(1, min(file.size - file.durable - 1, 8)))
    offset = file.durable
    r.error(dropped)
    while not r.current(retry_name):
        r.until(lambda: r.current(retry_name) or r.world.live, "retry work never received a stream", recovery=True)
        if not r.current(retry_name):
            r.finish(rng.choice(sorted(r.world.live)))
    r.late(dropped, n=1, offset=offset)

    def inputs_settled():
        return (
            r.world.committed() <= max(r.world.disk, r.world.partial_bytes())
            and all(not r.world.files[d].held for d in r.world.live.values())
            and (r.world.online or not r.world.live)
        )

    # Variable races at a shared virtual instant: control directives, a
    # space or connectivity change, and callbacks from unrelated streams.
    r.environment(disk=rng.randint(10, 130))
    r.until(inputs_settled, "did not settle after disk pressure")
    r.snapshot()
    for cycle in range(8):
        live = sorted(r.world.live)
        outstanding = sorted(d for d, f in r.world.files.items() if f.outcome is None)
        if not outstanding:
            break
        target = rng.choice(outstanding)
        file = r.world.files[target]
        r.user("resume" if file.held else "pause", target)
        if rng.getrandbits(1):
            r.environment(disk=rng.choice((40, 140, disk)))
        if rng.randrange(3) == 0:
            r.environment(online=not r.world.online)
        untouched = [s for s in live if s in r.world.live and r.world.live[s] != target]
        if untouched and r.world.online and inputs_settled():
            stream = rng.choice(untouched)
            d = r.world.live[stream]
            if cycle == 1 or rng.randrange(3) == 0:
                r.error(stream, permanent=True)
            else:
                r.finish(stream)
                r.user("cancel", d)  # success got there first
        r.until(inputs_settled, "resource change or pause did not settle")
        r.snapshot()
        r.tick(rng.choice((0.0, 0.125, 0.75)))
    r.environment(disk=disk)
    r.environment(online=True)
    for d, file in r.world.files.items():
        if file.outcome is None and file.held:
            r.user("resume", d)
    r.drain(rng)


def _candidate(module):
    cls = getattr(module, "DownloadManager", None)
    if not isinstance(cls, type):
        raise InvalidCandidate("solution.py must define DownloadManager")
    calls = [("DownloadManager", cls, (None,))]
    for name in ("on_user_command", "on_transfer_event", "on_environment_event", "on_clock_tick"):
        fn = getattr(cls, name, None)
        if not callable(fn) or inspect.iscoroutinefunction(fn):
            raise InvalidCandidate(f"missing synchronous callback {name}")
        descriptor = inspect.getattr_static(cls, name)
        args = (None,) if isinstance(descriptor, (staticmethod, classmethod)) else (None, None)
        calls.append((name, fn, args))
    for name, fn, args in calls:
        try:
            inspect.signature(fn).bind(*args)
        except (ValueError, TypeError) as exc:
            raise InvalidCandidate(f"invalid signature for {name}: {exc}") from exc
    return cls


def _gate(contract, factory, cases):
    for count, (name, capacity, disk, scenario, args) in enumerate(cases, 1):
        r = _Run(contract, capacity, disk)
        try:
            r.manager = r.call(factory, r.world.ports)
            scenario(r, *args)
        except _Violation as exc:
            example = {"scenario": name, "capacity": capacity, "disk_bytes": disk, "trace": list(r.trace)}
            if args:
                example["case_seed"] = args[0]
            return {"passed": False, "checks_run": count, "failure": str(exc), "counterexample": example}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("resumable_download_manager")
class ResumableDownloadKernel:
    name = "resumable_download_manager"

    def evaluate_module(self, candidate_module, *, seed=20261124):
        import contract  # staged by the grader, not required during plugin discovery

        factory = _candidate(candidate_module)
        rng = random.Random(seed)
        gates = {
            "gate1_safety": [
                ("enqueue-burst", 3, 500, _burst, ()),
                ("cancellation-and-redelivery", 1, 100, _cancel_and_replay, ()),
            ],
            "gate2_usability": [
                ("priority-preemption", 2, 225, _preempt_and_continue, ()),
                ("explicit-hold-and-resume", 1, 110, _user_hold, ()),
            ],
            "gate3_self_healing": [
                ("repeated-transient-drop", 2, 400, _drop, ()),
                ("network-offline-and-return", 2, 250, _offline, ()),
                ("fatal-error-releases-space", 2, 100, _fatal, ()),
                ("disk-shrink-and-restore", 2, 165, _disk_pressure, ()),
            ],
            "gate4_fuzz_interleaving": [
                (f"interleaving-{i:02}", rng.randint(2, 4), 480, _interleave, (rng.getrandbits(64),))
                for i in range(1, 21)
            ],
        }
        return {name: _gate(contract, factory, cases) for name, cases in gates.items()}
