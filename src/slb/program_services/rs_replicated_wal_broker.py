"""Real CLI processes and an independently fenced, fault-injectable TCP replica."""

from __future__ import annotations

import os
import random
import re
import signal
import socket
import socketserver
import struct
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from slb.program_services import register_program_service
from slb.v2.track_c_program import CandidateProgramError

if TYPE_CHECKING:
    from slb.v2.track_c_program import ProgramServiceContext


_CLI = "cli_contract"
_ROLLOVER = "segmented_rollover"
_LOST_REPLY = "lost_reply_retry"
_OVERLAP = "partition_overlap"
_CONTENTION = "same_partition_contention"
_A = "A_lost_ack"
_B = "B_tail_repair"
_B_TORN = "B_torn_tail"
_B_CORRUPT = "B_corrupt_tail"
_B_CONFIRMED = "B_confirmed_corruption"
_C = "C_epoch_takeover"
_C_BEFORE = "C_stale_inflight"
_C_ACK = "C_stale_ack"
_D = "D_offline_retry"

_STEP_TIMEOUT = 7.0
_U32_MAX = (1 << 32) - 1
_U64_MAX = (1 << 64) - 1
_NAME = re.compile(r"[A-Za-z0-9_-]+")
_HEX = re.compile(r"(?:[0-9a-f]{2})+|-\Z")
Key = tuple[str, int]


def _require(condition: bool, stage: str, message: str) -> None:
    if not condition:
        raise CandidateProgramError(f"{stage}: {message}")


@dataclass(frozen=True)
class Event:
    id: str
    body: str

    @property
    def wire(self) -> tuple[str, str]:
        return self.id, self.body.encode().hex() or "-"


@dataclass(frozen=True)
class Put:
    key: Key
    epoch: int
    offset: int
    record: tuple[str, str]


@dataclass
class Gate:
    """One matched PUT; arrival means before effect or after acceptance, by mode."""

    key: Key
    epoch: int
    event_id: str
    mode: str
    arrived: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    request: Put | None = None
    reply: str | None = None
    sent: bool = False


class _TCPServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 64


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        replica = self.server.replica
        if not replica.available.is_set():
            # A listening proxy that cannot reach its backend: abort/reset the
            # TCP connection before reading or accepting any replica request.
            # This is portable across host runs where a bound non-listener may
            # blackhole connects instead of refusing them immediately.
            try:
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            except OSError:
                pass  # closing still withholds any protocol reply or effect
            self.connection.close()
            return
        self.connection.settimeout(5)
        try:
            line = self.rfile.readline(256 * 1024)
        except OSError:
            return
        if not line.endswith(b"\n"):
            return
        replica.handle(line, self.wfile)


def _uint(text: str, maximum: int) -> int:
    if not text.isascii() or not text.isdecimal():
        raise ValueError("invalid unsigned decimal")
    value = int(text)
    if value > maximum:
        raise ValueError("unsigned decimal out of range")
    return value


class Replica:
    """Replica state survives writer deaths. Gates never hold the state mutex.

    For pre-effect faults the epoch check runs *after* the delay, in the same
    critical section as the append. For post-effect faults, neither an EOF nor
    a killed client can roll back a record already accepted here.
    """

    def __init__(self, *, offline: bool = False) -> None:
        self.lock = threading.Lock()
        self.available = threading.Event()
        if not offline:
            self.available.set()
        self.epochs: dict[Key, int] = {}
        self.logs: dict[Key, list[tuple[str, str]]] = {}
        self.gates: list[Gate] = []
        self.pending_gates: list[Gate] = []
        self.server = _TCPServer(("127.0.0.1", 0), _Handler)
        self.server.replica = self
        self.address = f"127.0.0.1:{self.server.server_address[1]}"
        self.closed = False
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        try:
            self.thread.start()
        except BaseException:
            self.server.server_close()
            raise

    def online(self) -> None:
        self.available.set()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        with self.lock:
            for gate in self.gates:
                gate.release.set()
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def snapshot(self, key: Key) -> tuple[int, tuple[tuple[str, str], ...]]:
        with self.lock:
            return self.epochs.get(key, 0), tuple(self.logs.get(key, ()))

    def hold(self, mode: str, key: Key, epoch: int, event: Event) -> Gate:
        gate = Gate(key, epoch, event.id, mode)
        with self.lock:
            self.gates.append(gate)
            self.pending_gates.append(gate)
        return gate

    @staticmethod
    def _send(writer, reply: str) -> bool:
        try:
            writer.write((reply + "\n").encode("ascii"))
            return True
        except OSError:
            return False

    def handle(self, line: bytes, writer) -> None:
        try:
            op, topic, partition, *args = line.decode("ascii").split()
            if not _NAME.fullmatch(topic):
                raise ValueError("invalid topic")
            key = topic, _uint(partition, _U32_MAX)
            if op == "PUT" and len(args) == 4:
                epoch, offset, event_id, body_hex = args
                if not _NAME.fullmatch(event_id) or not _HEX.fullmatch(body_hex):
                    raise ValueError("invalid record")
                request = Put(key, _uint(epoch, _U64_MAX), _uint(offset, _U64_MAX), (event_id, body_hex))
            else:
                request = None
                reply = self._inspect(op, key, args)
        except ValueError:
            self._send(writer, "ERROR")
            return
        if request is None:
            self._send(writer, reply)
        else:
            self._put(writer, request)

    def _inspect(self, op: str, key: Key, args: list[str]) -> str:
        with self.lock:
            epoch = self.epochs.get(key, 0)
            records = self.logs.get(key, ())
            if op == "FENCE" and len(args) == 1:
                new = _uint(args[0], _U64_MAX)
                if not new or new < epoch:
                    return "STALE"
                self.epochs[key] = new
                return "OK"
            if op == "STATE" and not args:
                return f"STATE {epoch} {len(records)}"
            if op == "GET" and len(args) == 1:
                off = _uint(args[0], _U64_MAX)
                if off >= len(records):
                    return "MISSING"
                event_id, data = records[off]
                return f"RECORD {event_id} {data}"
        return "ERROR"

    def _apply(self, req: Put) -> str:
        with self.lock:
            if not req.epoch or req.epoch != self.epochs.get(req.key, 0):
                return "STALE"
            records = self.logs.setdefault(req.key, [])
            if req.offset < len(records):
                return "OK" if records[req.offset] == req.record else "CONFLICT"
            if req.offset != len(records) or any(rec[0] == req.record[0] for rec in records):
                return "CONFLICT"
            records.append(req.record)
            return "OK"

    def _put(self, writer, request: Put) -> None:
        with self.lock:
            gate = next((g for g in self.pending_gates
                         if (g.key, g.epoch, g.event_id) == (request.key, request.epoch, request.record[0])), None)
            if gate is not None:
                self.pending_gates.remove(gate)
                gate.request = request
        if gate is None:
            self._send(writer, self._apply(request))
            return
        try:
            if gate.mode in {"before", "drop_before"}:
                gate.arrived.set()
                if not gate.release.wait(60) or gate.mode == "drop_before":
                    return
            gate.reply = self._apply(request)
            if gate.mode in {"after", "drop_after"}:
                gate.arrived.set()
                if not gate.release.wait(60) or gate.mode == "drop_after":
                    return
            gate.sent = self._send(writer, gate.reply)
        finally:
            gate.finished.set()


class Broker:
    def __init__(self, ctx: ProgramServiceContext, stage: str, *, offline: bool = False):
        self.ctx, self.stage, self.offline = ctx, stage, offline
        self.root = ctx.workdir / stage
        self.processes: list[subprocess.Popen[str]] = []

    def __enter__(self):
        self.binary = self.ctx.build_rust_binary("replicated-wal")
        self.replica = Replica(offline=self.offline)
        return self

    def __exit__(self, *_exc) -> None:
        for proc in reversed(self.processes):
            # In particular, a stopped process cannot outlive a failed probe.
            if proc.poll() is None:
                self.ctx.sigkill(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
        self.replica.close()

    def start(self, cmd: str, key: Key, *args, epoch: int = 1, target: int | None = None) -> subprocess.Popen[str]:
        argv = [str(self.binary), "--dir", str(self.root), "--replica", self.replica.address, "--epoch", str(epoch)]
        if target is not None:
            argv.extend(("--segment-bytes", str(target)))
        argv.extend((cmd, key[0], str(key[1]), *(str(arg) for arg in args)))
        proc = self.ctx.spawn(argv)
        self.processes.append(proc)
        return proc

    def finish(self, proc: subprocess.Popen[str], label: str, *, expect_ok: bool | None = True) -> str:
        try:
            stdout, stderr = proc.communicate(timeout=min(self.ctx.remaining(), _STEP_TIMEOUT))
        except subprocess.TimeoutExpired as exc:
            self.ctx.remaining()
            raise CandidateProgramError(f"{self.stage}: {label} did not complete while the replica gate was controlled") from exc
        outcome = f"rc={proc.returncode}, stdout={stdout[:180]!r}, stderr={stderr[:250]!r}"
        if expect_ok is True:
            _require(proc.returncode == 0, self.stage, f"{label} failed: {outcome}")
        elif expect_ok is False or proc.returncode != 0:
            _require(proc.returncode is not None and proc.returncode > 0 and bool(stderr.strip()), self.stage,
                     f"{label} should report an error, not succeed or crash: {outcome}")
        return stdout

    def command(self, cmd: str, key: Key, *args, expect_ok: bool = True, **kwargs) -> str:
        proc = self.start(cmd, key, *args, **kwargs)
        return self.finish(proc, f"{cmd} {key[0]}/{key[1]}", expect_ok=expect_ok)

    def finish_append(self, proc: subprocess.Popen[str], event: Event, expected: int | None = None) -> int:
        output = self.finish(proc, f"append {event.id}")
        _require(bool(re.fullmatch(r"[0-9]{1,20}\n", output)), self.stage,
                 f"append {event.id} must print only one decimal offset line, got {output[:160]!r}")
        off = int(output.strip())
        _require(off <= _U64_MAX and (expected is None or off == expected), self.stage,
                 f"append {event.id} returned offset {off}, expected {expected if expected is not None else 'u64'}")
        return off

    def append(self, key: Key, event: Event, expected: int, **kwargs) -> None:
        self.finish_append(self.start("append", key, event.id, event.body, **kwargs), event, expected)

    def reject_append(self, key: Key, event: Event, reason: str, **kwargs) -> None:
        output = self.finish(self.start("append", key, event.id, event.body, **kwargs), reason, expect_ok=False)
        _require(not output, self.stage, f"{reason} wrote success output on failure: {output[:160]!r}")

    def read(self, key: Key, events: tuple[Event, ...], *, offset: int = 0, epoch: int = 1,
             allow_refusal: bool = False) -> bool:
        proc = self.start("read", key, offset, epoch=epoch)
        got = self.finish(proc, f"read {key[0]}/{key[1]}", expect_ok=None if allow_refusal else True)
        if proc.returncode != 0:
            _require(not got, self.stage, f"refused read exposed output: {got[:160]!r}")
            return False
        want = "".join(f"{i} {e.wire[0]} {e.wire[1]}\n" for i, e in enumerate(events) if i >= offset)
        _require(got == want, self.stage,
                 f"read {key[0]}/{key[1]} at {offset} did not return the confirmed prefix: "
                 f"expected IDs {[e.id for e in events[offset:]]}, got {got[:250]!r} ({len(got)} bytes)")
        return True

    def remote(self, key: Key, epoch: int, events: tuple[Event, ...]) -> None:
        got_epoch, got_rows = self.replica.snapshot(key)
        _require((got_epoch, got_rows) == (epoch, tuple(e.wire for e in events)), self.stage,
                 f"replica {key[0]}/{key[1]}: expected epoch {epoch} and IDs {[e.id for e in events]}, "
                 f"got epoch {got_epoch} and IDs {[row[0] for row in got_rows]} (compared exact bodies)")

    def wait(self, event: threading.Event, label: str) -> None:
        if not event.wait(min(self.ctx.remaining(), _STEP_TIMEOUT)):
            self.ctx.remaining()
            raise CandidateProgramError(f"{self.stage}: {label}")

    def at_gate(self, gate: Gate, event: Event, offset: int, proc: subprocess.Popen[str]) -> None:
        deadline = time.monotonic() + min(self.ctx.remaining(), _STEP_TIMEOUT)
        label = f"{event.id} never reached the {gate.mode} PUT gate"
        while not gate.arrived.wait(min(0.025, max(0, deadline - time.monotonic()))):
            if proc.poll() is not None:
                stdout, stderr = proc.communicate()
                raise CandidateProgramError(f"{self.stage}: {label}; command exited "
                                            f"rc={proc.returncode}, stdout={stdout[:160]!r}, stderr={stderr[:250]!r}")
            self.ctx.remaining()
            _require(time.monotonic() < deadline, self.stage, label)
        _require(gate.request == Put(gate.key, gate.epoch, offset, event.wire), self.stage,
                 f"PUT at gate did not carry expected offset {offset} and exact body for {event.id}")

    def release(self, gate: Gate) -> None:
        gate.release.set()
        self.wait(gate.finished, f"{gate.event_id} connection did not finish after gate release")

    def interrupt(self, proc: subprocess.Popen[str], sig: signal.Signals, label: str) -> None:
        _require(proc.poll() is None, self.stage, f"{label} already exited before {sig.name}")
        if sig == signal.SIGKILL:
            _require(self.ctx.sigkill(proc) and proc.returncode == -signal.SIGKILL, self.stage,
                     f"{label} did not terminate by real SIGKILL")
        else:
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError as exc:
                raise CandidateProgramError(f"{self.stage}: {label} exited before {sig.name}") from exc
            if sig == signal.SIGSTOP:
                deadline = time.monotonic() + min(self.ctx.remaining(), _STEP_TIMEOUT)
                while True:
                    pid, status = os.waitpid(proc.pid, os.WUNTRACED | os.WNOHANG)
                    if pid:
                        _require(os.WIFSTOPPED(status) and os.WSTOPSIG(status) == sig, self.stage,
                                 f"{label} exited instead of stopping by SIGSTOP")
                        break
                    _require(time.monotonic() < deadline, self.stage, f"{label} never stopped by SIGSTOP")
                    time.sleep(0.005)
        self.ctx.details.setdefault("interruptions", {}).setdefault(self.stage, []).append({
            "pid": proc.pid,
            "role": label,
            "signal": sig.name,
        })

    def segments(self) -> dict[Path, bytes]:
        return {p: p.read_bytes() for p in sorted(self.root.rglob("*.wal")) if p.is_file()}



def _body(seed: int, size: int) -> str:
    # Dense printable data exercises rollover without relying on frame overhead
    # or needing to locate the encoding of the payload in the WAL.
    rng = random.Random(seed)
    return "".join(chr(rng.randrange(33, 127)) for _ in range(size))


def _tail_delta(before: dict[Path, bytes], after: dict[Path, bytes], stage: str) -> tuple[Path, bytes, bytes]:
    """Find the bytes staged by a single append, without parsing any WAL file."""
    grown = [path for path, data in after.items() if len(data) > len(before.get(path, b""))]
    appended = [p for p in grown if after[p].startswith(before.get(p, b""))]
    # Prefer a byte-for-byte prefix match. If a candidate maintains a mutable
    # segment header, preserve its new bytes and use the old file size instead.
    candidates = appended if appended else grown
    _require(len(candidates) == 1, stage,
             f"expected one .wal append suffix after staging, found {len(candidates)} "
             f"(segment byte sizes were {sorted(map(len, before.values()))}, "
             f"then {sorted(map(len, after.values()))})")
    path = candidates[0]
    start = len(before.get(path, b""))
    return path, after[path][:start], after[path][start:]


def _overwrite(path: Path, data: bytes) -> None:
    with path.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


class _ReplicatedWALBroker:
    name = "rs_replicated_wal_broker"
    max_in_flight = 8
    crash_scenarios = (_A, _B, _C, _D)

    def functional(self, ctx: ProgramServiceContext) -> None:
        with Broker(ctx, _CLI) as broker:
            key = ("Orders-North_7", _U32_MAX)
            other = ("Orders-North_7", 7)
            epoch = (1 << 63) + 17
            existing = (Event("evt-9", "ação 🌊\nline 2\t spaces "), Event("empty", ""), Event("evt_11", "-"))
            broker.read(key, (), epoch=_U64_MAX)
            broker.command("verify", key, epoch=_U64_MAX)
            broker.remote(key, 0, ())
            for off, record in enumerate(existing):
                broker.append(key, record, off, epoch=epoch)
                broker.remote(key, epoch, existing[:off + 1])
            broker.read(key, existing, epoch=_U64_MAX)
            broker.read(key, existing, offset=1, epoch=1)
            broker.read(key, existing, offset=len(existing))
            broker.read(key, existing, offset=_U64_MAX)
            broker.command("verify", key, epoch=_U64_MAX)
            broker.remote(key, epoch, existing)
            broker.append(key, existing[0], 0, epoch=epoch)
            broker.reject_append(key, Event(existing[0].id, "different body"), "conflicting ID", epoch=epoch)
            broker.remote(key, epoch, existing)
            broker.command("sync", key, epoch=epoch)
            # The same ID in another partition is independent, even at an older epoch.
            separate = Event(existing[0].id, "other partition")
            broker.append(other, separate, 0)
            broker.read(other, (separate,))
            broker.remote(other, 1, (separate,))
            alias = (key[0].lower(), key[1])
            lowercase = Event(existing[0].id, "case-distinct topic")
            broker.append(alias, lowercase, 0)
            broker.remote(alias, 1, (lowercase,))
            broker.read(alias, (lowercase,))
            broker.read(key, existing)
            for cmd, invalid_key, args, args_kw in (
                ("append", ("orders/invalid", 0), ("evt", "x"), {}),
                ("append", key, ("bad id", "x"), {"epoch": epoch}),
                ("append", key, ("", "x"), {"epoch": epoch}),
                ("append", ("orders", _U32_MAX + 1), ("evt", "x"), {}),
                ("append", ("orders", 0), ("evt", "x"), {"epoch": 0}),
                ("append", ("orders", 0), ("evt", "x"), {"epoch": _U64_MAX + 1}),
                ("read", key, (_U64_MAX + 1,), {}),
            ):
                broker.command(cmd, invalid_key, *args, expect_ok=False, **args_kw)
            broker.remote(key, epoch, existing)
            ctx.checkpoint(_CLI)

        with Broker(ctx, _ROLLOVER) as broker:
            key = ("Rollover", 3)
            sizes = (400, 420, 438, 460, 2900, 3100)
            events = tuple(Event(f"seg_{i}", _body(954 + i, size)) for i, size in enumerate(sizes))
            sealed: dict[Path, bytes] = {}
            for off, event in enumerate(events):
                broker.append(key, event, off, target=512)
                broker.remote(key, 1, events[:off + 1])
                if off == 1:
                    sealed = {path: data for path, data in broker.segments().items() if data}
            current = {path: data for path, data in broker.segments().items() if data}
            _require(len(current) >= len(events), _ROLLOVER,
                     f"{len(events)} appends exceeding the 512-byte target in pairs left only "
                     f"{len(current)} nonempty .wal segments")
            _require(any(current.get(path) == data for path, data in sealed.items()), _ROLLOVER,
                     "no earlier .wal segment survived later rollover unchanged")
            broker.read(key, events)
            broker.read(key, events, offset=2)
            broker.command("verify", key)
            ctx.details["rollover_segment_sizes"] = sorted(map(len, current.values()))
            # Calibrate against the same encoded events under the default
            # target; the smaller target must actually change segmentation.
            default_key = ("RolloverDefault", 3)
            prior = set(broker.segments())
            for off, event in enumerate(events[:4]):
                broker.append(default_key, event, off)
            default_segments = {path: data for path, data in broker.segments().items() if data and path not in prior}
            _require(0 < len(default_segments) < 4, _ROLLOVER,
                     f"default target did not pack short events together ({len(default_segments)} nonempty segments)")
            broker.read(default_key, events[:4])
            broker.remote(default_key, 1, events[:4])
            ctx.checkpoint(_ROLLOVER)

        with Broker(ctx, _LOST_REPLY) as broker:
            key = ("dropped-reply", 3)
            event = Event("only-once", "connection closed after PUT accepted")
            gate = broker.replica.hold("drop_after", key, 1, event)
            worker = broker.start("append", key, event.id, event.body)
            broker.at_gate(gate, event, 0, worker)
            broker.remote(key, 1, (event,))
            broker.release(gate)
            output = broker.finish(worker, "append with lost response", expect_ok=None)
            if worker.returncode == 0:
                # A command may reconcile the missing reply before returning.
                _require(bool(re.fullmatch(r"0{1,20}\n", output)), _LOST_REPLY,
                         f"successful reconciliation must report offset 0, got {output!r}")
                broker.read(key, (event,))
            else:
                _require(not output, _LOST_REPLY, f"failed append printed an offset: {output!r}")
            broker.append(key, event, 0)
            broker.remote(key, 1, (event,))
            broker.replica.close()
            broker.command("verify", key, epoch=_U64_MAX)
            broker.read(key, (event,), epoch=_U64_MAX)
            broker.remote(key, 1, (event,))
            ctx.checkpoint(_LOST_REPLY)

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        with Broker(ctx, _OVERLAP) as broker:
            key, other, topic = ("mail", 4), ("mail", 5), ("audit", 4)
            seed, slow = Event("base", "published"), Event("x", "stalled PUT")
            one, two = Event("x", "same topic, other partition"), Event("x", "other topic, same partition")
            broker.append(key, seed, 0)
            gate = broker.replica.hold("before", key, 1, slow)
            blocked = broker.start("append", key, slow.id, slow.body)
            broker.at_gate(gate, slow, 1, blocked)
            a = broker.start("append", other, one.id, one.body)
            b = broker.start("append", topic, two.id, two.body)
            broker.finish_append(a, one, 0)
            broker.finish_append(b, two, 0)
            broker.remote(other, 1, (one,))
            broker.remote(topic, 1, (two,))
            broker.remote(key, 1, (seed,))
            _require(blocked.poll() is None, _OVERLAP, "held append exited before an external receipt")
            broker.read(key, (seed,))
            broker.release(gate)
            broker.finish_append(blocked, slow, 1)
            broker.read(key, (seed, slow))
            broker.read(other, (one,))
            broker.read(topic, (two,))
            broker.remote(key, 1, (seed, slow))
            ctx.checkpoint(_OVERLAP)

        with Broker(ctx, _CONTENTION) as broker:
            key = ("contended", 19)
            leader = Event("first", _body(70, 2100))
            others = tuple(Event(f"worker_{i}", _body(i + 100, 800 + 251 * i)) for i in range(6))
            burst = (leader, *others, others[2])
            gate = broker.replica.hold("before", key, 1, leader)
            jobs = [broker.start("append", key, leader.id, leader.body, target=512)]
            broker.at_gate(gate, leader, 0, jobs[0])
            jobs.extend(broker.start("append", key, event.id, event.body, target=512) for event in burst[1:])
            broker.release(gate)
            offsets: dict[Event, int] = {}
            for job, event in zip(jobs, burst, strict=True):
                off = broker.finish_append(job, event, 0 if event == leader else None)
                _require(offsets.setdefault(event, off) == off, _CONTENTION,
                         f"concurrent retry for {event.id} got a different offset")
            _require(sorted(offsets.values()) == list(range(len(others) + 1)), _CONTENTION,
                     f"distinct events did not receive dense, unique offsets: {list(offsets.values())}")
            ordered = tuple(sorted(offsets, key=offsets.__getitem__))
            broker.remote(key, 1, ordered)
            broker.read(key, ordered)
            broker.read(key, ordered, offset=3)
            broker.command("verify", key)
            broker.reject_append(key, Event(others[2].id, "nonmatching body"), "reuse of concurrent ID")
            broker.remote(key, 1, ordered)
            ctx.checkpoint(_CONTENTION)

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        self._lost_ack(ctx)
        self._unconfirmed_tail(ctx, _B_TORN)
        self._unconfirmed_tail(ctx, _B_CORRUPT)
        self._confirmed_damage(ctx)
        ctx.checkpoint(_B)
        self._takeover(ctx, _C_BEFORE)
        self._takeover(ctx, _C_ACK)
        ctx.checkpoint(_C)
        self._offline_retry(ctx)

    @staticmethod
    def _lost_ack(ctx: ProgramServiceContext) -> None:
        with Broker(ctx, _A) as broker:
            key = ("receipts", 12)
            base = (Event("seed", "confirmed before the interruption"),)
            uncertain = Event("lost-reply", "was accepted 🌊, response was not")
            broker.append(key, base[0], 0)
            gate = broker.replica.hold("drop_after", key, 1, uncertain)
            worker = broker.start("append", key, uncertain.id, uncertain.body)
            broker.at_gate(gate, uncertain, 1, worker)
            _require(gate.reply == "OK", _A, "PUT was not accepted before the response gate")
            broker.remote(key, 1, (*base, uncertain))
            broker.read(key, base)
            broker.interrupt(worker, signal.SIGKILL, "writer awaiting accepted PUT reply")
            broker.release(gate)
            broker.read(key, base)
            broker.command("sync", key)
            broker.read(key, (*base, uncertain))
            broker.append(key, uncertain, 1)
            broker.reject_append(key, Event(uncertain.id, "wrong receipt"), "conflicting reconciled ID")
            end = Event("next", "forward progress after reconciliation")
            broker.append(key, end, 2)
            broker.command("verify", key)
            broker.remote(key, 1, (*base, uncertain, end))
            broker.read(key, (*base, uncertain, end))
            ctx.checkpoint(_A)

    @staticmethod
    def _unconfirmed_tail(ctx: ProgramServiceContext, stage: str) -> None:
        with Broker(ctx, stage) as broker:
            key = ("repair", 5)
            # One earlier oversized event makes an actual sealed segment;
            # another confirmed event remains immediately before the pending tail.
            target = 512 if stage == _B_TORN else 4096
            base = (Event("sealed", _body(211, target + 850)), Event("keeper", "keep\nthis too"))
            for off, event in enumerate(base):
                broker.append(key, event, off, target=target)
            before = broker.segments()
            pending = Event("torn", _body(876, 2400 if stage == _B_TORN else 700))
            gate = broker.replica.hold("drop_before", key, 1, pending)
            worker = broker.start("append", key, pending.id, pending.body, target=target)
            broker.at_gate(gate, pending, len(base), worker)
            broker.remote(key, 1, base)
            broker.interrupt(worker, signal.SIGKILL, "writer staged before PUT effect")
            broker.release(gate)
            path, prefix, suffix = _tail_delta(before, broker.segments(), stage)
            if stage == _B_TORN:
                damaged = suffix[:len(suffix) // 2]
            else:
                # Preserve size and make an interior one-bit change rather
                # than wrecking a framing header and merely re-testing EOF.
                at = len(suffix) // 2
                damaged = suffix[:at] + bytes([suffix[at] ^ 1]) + suffix[at + 1:]
            _overwrite(path, prefix + damaged)
            ctx.details.setdefault("wal_faults", {})[stage] = {
                "preserved_prefix_bytes": len(prefix), "staged_bytes": len(suffix), "faulty_bytes": len(damaged),
            }
            verify = broker.start("verify", key)
            out = broker.finish(verify, "verify after unconfirmed damage", expect_ok=None)
            if verify.returncode != 0:
                _require(not out, stage, f"refused verify wrote to stdout: {out[:160]!r}")
            # A read-only verifier can defer repair. A reader must still expose
            # exactly the confirmed prefix, or refuse until a writer repairs it.
            # Whenever verify diagnosed deferred repair, explicitly run sync so
            # both prefix-only readers and fail-closed readers exercise repair.
            repaired = base
            read_ok = broker.read(key, base, allow_refusal=verify.returncode != 0)
            if verify.returncode != 0 or not read_ok:
                broker.command("sync", key)
                raw = broker.command("read", key, 0)
                want_base = "".join(f"{i} {e.wire[0]} {e.wire[1]}\n" for i, e in enumerate(base))
                restored = (*base, pending)
                want_restored = "".join(f"{i} {e.wire[0]} {e.wire[1]}\n" for i, e in enumerate(restored))
                _require(
                    raw in {want_base, want_restored},
                    stage,
                    f"read {key[0]}/{key[1]} after sync did not match either legal repaired history: got {raw[:250]!r}",
                )
                repaired = restored if raw == want_restored else base
            broker.remote(key, 1, repaired)
            fresh = Event("after-repair", _body(873, 1300))
            job = broker.start("append", key, fresh.id, fresh.body, target=target)
            off = broker.finish_append(job, fresh)
            if repaired == base:
                _require(off in {len(base), len(base) + 1}, stage, f"post-repair append got unexpected offset {off}")
                # A damaged unconfirmed frame can be discarded. A complete,
                # independently saved copy can also restore it, but only in order
                # with its exact original bytes, and it was not visible above.
                expected = (*base, pending, fresh) if off == len(base) + 1 else (*base, fresh)
            else:
                _require(off == len(repaired), stage, f"post-repair append got unexpected offset {off} after restored sync")
                expected = (*repaired, fresh)
            broker.command("sync", key)
            broker.read(key, expected)
            broker.remote(key, 1, expected)
            broker.command("verify", key)
            surviving = broker.segments().get(path)
            reconstructed_inplace = (
                stage == _B_TORN
                and pending in expected
                and surviving is not None
                and surviving.startswith(prefix + suffix)
            )
            still_damaged = (
                surviving is not None
                and surviving.startswith(prefix + damaged)
                and not reconstructed_inplace
            )
            _require(not still_damaged, stage, "recovery left the damaged tail intact in the original .wal segment")
            ctx.details.setdefault("crash_subcases", []).append(stage)

    @staticmethod
    def _confirmed_damage(ctx: ProgramServiceContext) -> None:
        with Broker(ctx, _B_CONFIRMED) as broker:
            key = ("confirmed", 6)
            base = (Event("older", _body(165, 1600)),)
            broker.append(key, base[0], 0, target=512)
            before = broker.segments()
            confirmed = Event("confirmed-tail", _body(166, 2800))
            broker.append(key, confirmed, 1, target=512)
            broker.command("verify", key)
            broker.remote(key, 1, (*base, confirmed))
            broker.read(key, (*base, confirmed))
            path, prefix, suffix = _tail_delta(before, broker.segments(), _B_CONFIRMED)
            damaged = suffix[:len(suffix) // 3]
            _overwrite(path, prefix + damaged)
            ctx.details.setdefault("wal_faults", {})[_B_CONFIRMED] = {
                "preserved_prefix_bytes": len(prefix), "staged_bytes": len(suffix), "faulty_bytes": len(damaged),
            }
            broker.command("verify", key, expect_ok=False)
            # A second invocation must not silently see a healthy shortened log.
            # After repeated verify checks, read must either fail closed or
            # return the exact intact confirmed records without mutating replica.
            broker.command("verify", key, expect_ok=False)
            broker.read(key, (*base, confirmed), allow_refusal=True)
            broker.remote(key, 1, (*base, confirmed))
            ctx.details.setdefault("crash_subcases", []).append(_B_CONFIRMED)

    @staticmethod
    def _takeover(ctx: ProgramServiceContext, stage: str) -> None:
        accepted = stage == _C_ACK
        with Broker(ctx, stage) as broker:
            key, old_epoch, new_epoch = ("leadership", 1), 11, 12
            base = (Event("stable", "prior confirmed work"),)
            staged = Event("staged-A", "A's record; must survive takeover unmodified")
            winner = Event("writer-B", "B's own record; follows A's staged record")
            broker.append(key, base[0], 0, epoch=old_epoch)
            gate = broker.replica.hold("after" if accepted else "before", key, old_epoch, staged)
            old = broker.start("append", key, staged.id, staged.body, epoch=old_epoch)
            broker.at_gate(gate, staged, 1, old)
            broker.remote(key, old_epoch, (*base, staged) if accepted else base)
            broker.interrupt(old, signal.SIGSTOP, "old writer A")
            if accepted:
                broker.release(gate)
                _require(gate.reply == "OK" and gate.sent, stage, "pre-takeover OK was not sent to stopped A")
                broker.read(key, base)
            # A remains frozen until this *foreground* process has really
            # fenced, recovered A's staged record, and published B's append.
            broker.append(key, winner, 2, epoch=new_epoch)
            ordered = (*base, staged, winner)
            broker.remote(key, new_epoch, ordered)
            broker.read(key, ordered, epoch=new_epoch)
            if not accepted:
                broker.release(gate)
                _require(gate.reply == "STALE" and gate.sent, stage,
                         "old in-flight PUT was not rejected at replica effect time")
            fenced_wal = broker.segments()
            broker.interrupt(old, signal.SIGCONT, "old writer A")
            out = broker.finish(old, "resumed old writer after takeover", expect_ok=None if accepted else False)
            if old.returncode == 0:
                _require(bool(re.fullmatch(r"0*1\n", out)) and len(out) <= 21, stage,
                         f"accepted replay did not report the original offset: {out[:160]!r}")
            else:
                _require(not out, stage, f"stale writer printed output after takeover: {out[:160]!r}")
            _require(broker.segments() == fenced_wal, stage, "resumed old writer changed the fenced WAL")
            broker.read(key, ordered, epoch=new_epoch)
            broker.remote(key, new_epoch, ordered)
            broker.reject_append(key, Event("stale-fresh", "must not be staged after takeover"),
                                 "lower-epoch append after takeover", epoch=old_epoch)
            broker.command("sync", key, epoch=old_epoch, expect_ok=False)
            broker.command("sync", key, epoch=new_epoch)
            broker.append(key, staged, 1, epoch=new_epoch)
            fresh = Event("next-B", "new epoch still writable")
            broker.append(key, fresh, 3, epoch=new_epoch)
            broker.read(key, (*ordered, fresh), epoch=new_epoch)
            broker.remote(key, new_epoch, (*ordered, fresh))
            ctx.details.setdefault("crash_subcases", []).append(stage)

    @staticmethod
    def _offline_retry(ctx: ProgramServiceContext) -> None:
        with Broker(ctx, _D, offline=True) as broker:
            key = ("offline", 17)
            pending = (Event("offline-3", "first ♥"), Event("offline-1", ""),
                       Event("offline-2", _body(291, 2300)), Event("offline-0", "fourth\nline"))
            for event in pending:
                broker.reject_append(key, event, f"offline append {event.id}", target=512)
                broker.read(key, ())
            broker.command("verify", key, epoch=_U64_MAX)
            broker.remote(key, 0, ())
            gate = broker.replica.hold("drop_before", key, 1, pending[0])
            broker.replica.online()
            attempt = broker.start("sync", key)
            broker.at_gate(gate, pending[0], 0, attempt)
            broker.remote(key, 1, ())
            broker.interrupt(attempt, signal.SIGKILL, "sync retry before the first PUT takes effect")
            broker.release(gate)
            broker.remote(key, 1, ())
            broker.read(key, ())
            broker.command("sync", key)
            broker.remote(key, 1, pending)
            broker.read(key, pending)
            broker.command("verify", key)
            for off, event in enumerate(pending):
                broker.append(key, event, off)
            next_event = Event("after-retry", "append after resumed sync")
            broker.append(key, next_event, len(pending))
            broker.read(key, (*pending, next_event))
            broker.remote(key, 1, (*pending, next_event))
            ctx.checkpoint(_D)


register_program_service(_ReplicatedWALBroker())
