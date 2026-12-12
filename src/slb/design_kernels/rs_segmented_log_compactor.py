"""Black-box calibration for the segmented-log Rust kernel.

The judge models a versioned dictionary and finite reader leases. Physical
state is observed through the private World implementation, never by examining
candidate data structures. Segment layout and reclamation policy are free.
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessSession

Record = tuple[int, str, str | None]
Command = tuple[int, str, tuple[Any, ...]]
FUZZ_SEEDS = 24


def _compile(stage: Path) -> Path:
    rustc = shutil.which("rustc")
    if rustc is None:
        raise RuntimeError("rustc is required to grade the Rust kernel")
    env = dict(os.environ)
    # The isolated worker's HOME is the staging directory. For a default
    # rustup installation, recover the toolchain location from its PATH shim
    # unless the parent already provided RUSTUP_HOME.
    shim = Path(rustc)
    if "RUSTUP_HOME" not in env and shim.parent.name == "bin" and shim.parent.parent.name == ".cargo":
        rustup_home = shim.parent.parent.parent / ".rustup"
        if rustup_home.is_dir():
            env["RUSTUP_HOME"] = str(rustup_home)
    env["RUSTUP_AUTO_INSTALL"] = "0"
    toolchain = subprocess.run([rustc, "--version"], cwd=stage, env=env, capture_output=True)
    if toolchain.returncode:
        raise RuntimeError(f"Rust toolchain unavailable: {toolchain.stderr.decode(errors='replace').strip()}")

    harness = stage / "src/bin/slb_harness.rs"
    if not harness.is_file():
        raise RuntimeError("missing private Rust harness")
    library = stage / "libslb_candidate.rlib"
    binary = stage / "_slb_harness"
    for args in (
        ["--crate-name", "slb_candidate", "--crate-type", "rlib", "src/lib.rs", "-o", str(library)],
        ["--crate-name", "slb_harness", str(harness), "--extern", f"slb_candidate={library}", "-o", str(binary)],
    ):
        result = subprocess.run([rustc, "--edition=2024", *args], cwd=stage, env=env, capture_output=True)
        if result.returncode:
            diagnostic = result.stderr.decode(errors="replace").strip()
            raise InvalidCandidate(f"rustc failed (status {result.returncode}): {diagnostic}")
    return binary


def _hex(value: str) -> str:
    return value.encode("utf-8").hex() or "-"


def _value(token: str | None) -> str | None:
    if token is None:
        return None
    return "" if token == "-" else bytes.fromhex(token).decode("utf-8")


class Counterexample(AssertionError):
    def __init__(self, failure: str, details: dict[str, Any]):
        super().__init__(failure)
        self.details = details


@dataclass
class Snapshot:
    view: dict[str, Record]
    pins: set[int]
    expires: int


class Trial:
    def __init__(self, session: ProcessSession, scenario: str, lease: int, random_seed: int | None):
        self.session = session
        self.scenario = scenario
        self.lease = lease
        self.random_seed = random_seed
        self.now = 0
        self.version = 0
        self.history: list[Command] = []
        self.trace: list[dict[str, Any]] = []
        self.live: dict[str, Record] = {}
        self.readers: dict[int, Snapshot] = {}
        initial = self._call(f"init {lease}")
        self.head = initial["head"]
        self.disk = self._disk(initial)
        self.require(self.disk == {self.head: []} and not initial["violations"], "world did not start empty")

    def _call(self, line: str) -> dict[str, Any]:
        try:
            return self.session.call({"cmd": line})
        except TimeoutError as exc:
            raise self.counterexample(str(exc)) from exc

    def counterexample(self, failure: str, **details: Any) -> Counterexample:
        return Counterexample(failure, {
            "scenario": self.scenario, "seed": self.random_seed, "lease": self.lease,
            "trace": self.trace[-24:], **details,
        })

    def require(self, condition: bool, failure: str, **details: Any) -> None:
        if not condition:
            raise self.counterexample(failure, **details)

    @staticmethod
    def _disk(response: dict[str, Any]) -> dict[int, list[Record]]:
        return {segment: [(version, _value(key), _value(value)) for version, key, value in records]
                for segment, records in response["segments"]}

    def emit(self, kind: str, *args: Any) -> Command:
        # Event IDs are opaque, not a monotonic high-water mark. Multiplying
        # by an odd number permutes the 64-bit space without collisions.
        event_id = (len(self.history) + 1) * 0x9E3779B97F4A7C15 % (1 << 64)
        command = (event_id, kind, args)
        self.history.append(command)
        self._step(command, replay=False)
        return command

    def replay(self, command: Command) -> None:
        self._step(command, replay=True)

    def _step(self, command: Command, *, replay: bool) -> None:
        event_id, kind, args = command
        self.trace.append({"id": event_id, "event": kind, "args": args, "replay": replay, "time": self.now})
        suffix = "".join(" " + (_hex(arg) if isinstance(arg, str) else str(arg)) for arg in args)
        response = self._call(f"{event_id} {kind}{suffix}")
        self.require(not response["violations"], "invalid storage operation", violations=response["violations"])
        disk, head, removed = self._disk(response), response["head"], set(response["removed"])
        if replay:
            self.require(disk == self.disk and head == self.head and not removed and response["appends"] == 0,
                         "event replay changed storage")
            return

        want_append = kind in ("put", "delete")
        self.require(response["appends"] == int(want_append),
                     f"{kind} must append exactly one record" if want_append else f"{kind} must not append")
        if kind == "rotate" and self.disk[self.head]:
            self.require(head != self.head and not disk[head], "rotation did not open a fresh empty head")
        else:
            self.require(head == self.head, "writable head changed outside a nonempty rotation")
        if want_append:
            key, value = args[0], args[1] if kind == "put" else None
            self.version += 1
            record = (self.version, key, value)
            self.require(disk[head] == self.disk[head] + [record], "write did not append to the current head")
            if value is None:
                self.live.pop(key, None)
            else:
                self.live[key] = record

        reply = response["reply"]
        if kind == "clock":
            self.now = args[0]
            self.readers = {r: snapshot for r, snapshot in self.readers.items() if snapshot.expires > self.now}
        elif kind == "close_reader":
            self.readers.pop(args[0], None)

        pinned = self._pins()
        lost = pinned & (removed | (self.disk.keys() - disk.keys()))
        self.require(not lost, "removed a pinned segment", segments=sorted(lost))

        latest: dict[str, Record] = {}
        for records in disk.values():
            for record in records:
                version, key, _ = record
                if key not in latest or version > latest[key][0]:
                    latest[key] = record
        current = {key: record for key, record in latest.items() if record[2] is not None}
        self.require(current == self.live, "current disk view disagrees with the acknowledged writes",
                     expected=self.live, actual=current)

        if kind == "open_reader":
            self.require(reply[0] == "opened", "open_reader did not return a snapshot", actual=reply)
            pins = set(reply[1])
            self.require(pins <= disk.keys() and not (removed & pins), "snapshot refers to missing storage")
            backed = {record for segment in pins for record in disk[segment]}
            self.require(all(record in backed for record in self.live.values()),
                         "snapshot pins do not back the visible versions", pins=sorted(pins))
            self.readers[args[0]] = Snapshot(dict(self.live), pins, self.now + self.lease)
        elif kind == "read_key":
            reader, key = args
            snapshot = self.readers.get(reader)
            if snapshot is None:
                self.require(reply == ["gone"], "unavailable reader did not return Gone", actual=reply)
            else:
                value = snapshot.view[key][2] if key in snapshot.view else None
                expected = ["value", None if value is None else _hex(value)]
                self.require(reply == expected, "reader did not see its opening view", expected=expected, actual=reply)
                snapshot.expires = self.now + self.lease
        else:
            self.require(reply == ["idle"], f"{kind} returned an unexpected reply", actual=reply)
        self.disk, self.head = disk, head

    def _pins(self) -> set[int]:
        return {segment for snapshot in self.readers.values() for segment in snapshot.pins}

    def settle(self, *, allow_readers: bool = False) -> None:
        # Not a required layout: permit several output files, a few steps per
        # victim, and temporary tombstones that still shadow protected values.
        assert allow_readers or not self.readers
        assert not self.disk[self.head]
        for _ in range(2 * len(self.disk) + 8):
            self.emit("compact_tick")
        pins = self._pins()
        protected = [record for segment in pins for record in self.disk[segment]]
        shadows = {key for _, key, value in protected if value is not None and key not in self.live}
        count = sum(map(len, self.disk.values()))
        self.require(len(self.disk) <= len(pins) + 4 and count <= len(protected) + len(self.live) + len(shadows),
                     "obsolete disk space did not converge", segments=len(self.disk), records=count,
                     pinned=sorted(pins), protected_records=len(protected), live_keys=len(self.live),
                     shadowed_keys=sorted(shadows))


def _pinned_history(t: Trial) -> None:
    t.emit("put", "key", "before")
    t.emit("put", "untouched", "")
    t.emit("rotate")
    t.emit("open_reader", 1)
    t.emit("put", "key", "after")
    t.emit("put", "late", "☃\t\n")
    t.emit("rotate")
    t.emit("open_reader", 2)
    t.emit("read_key", 2, "key")
    t.emit("read_key", 1, "key")
    t.emit("read_key", 1, "late")
    t.emit("close_reader", 2)
    for _ in range(6):
        t.emit("compact_tick")
    t.emit("read_key", 1, "untouched")
    t.emit("read_key", 1, "key")
    t.emit("read_key", 2, "key")
    # Opening on the writable head must not expose a later append to it.
    t.emit("put", "key", "on head")
    t.emit("open_reader", 3)
    t.emit("put", "key", "same head, later version")
    t.emit("rotate")
    t.emit("compact_tick")
    t.emit("read_key", 3, "key")
    t.emit("open_reader", 4)
    t.emit("read_key", 4, "key")


def _tombstone_shadow(t: Trial) -> None:
    t.emit("put", "deleted", "old value retained for reader")
    t.emit("put", "cohabitant", "live key sharing the old segment")
    t.emit("rotate")
    t.emit("open_reader", 1)
    t.emit("delete", "deleted")
    t.emit("put", "stable", "other live key")
    t.emit("rotate")
    for _ in range(6):
        t.emit("compact_tick")
    t.emit("open_reader", 2)
    t.emit("read_key", 2, "deleted")
    t.emit("read_key", 2, "cohabitant")
    t.emit("read_key", 1, "deleted")
    t.emit("put", "deleted", "")
    t.emit("rotate")
    t.emit("compact_tick")
    t.emit("read_key", 2, "deleted")
    t.emit("read_key", 2, "stable")
    t.emit("open_reader", 3)
    t.emit("read_key", 3, "deleted")


def _replays(t: Trial) -> None:
    compact = t.emit("compact_tick")
    put = t.emit("put", "key", "original")
    rotate = t.emit("rotate")
    opened = t.emit("open_reader", 1)
    read = t.emit("read_key", 1, "key")
    deletion = t.emit("delete", "key")
    t.emit("put", "key", "reinserted")
    t.replay(put)
    t.replay(deletion)
    t.replay(rotate)  # Would seal the new nonempty head if re-applied.
    clock = t.emit("clock", t.lease - 1)
    t.replay(opened)
    t.replay(read)
    t.emit("clock", t.lease)
    t.replay(clock)
    t.emit("read_key", 1, "key")
    t.replay(opened)  # A duplicate must not reanimate an expired reader.
    t.emit("read_key", 1, "key")
    t.emit("open_reader", 2)
    t.emit("read_key", 2, "key")
    closed = t.emit("close_reader", 2)
    t.replay(closed)
    t.emit("read_key", 2, "key")
    t.emit("rotate")
    t.replay(compact)  # The original empty-log tick had no work.


def _background_churn(t: Trial, count: int) -> None:
    for i in range(count):
        t.emit("put", "overwritten", str(i))
        t.emit("put", "ephemeral", f"temporary-{i}")
        t.emit("put", f"survivor-{i}", f"value-{i}")
        t.emit("rotate")
        t.emit("delete", "ephemeral")
        t.emit("put", f"survivor-{i}", f"replacement-{i}")
        t.emit("rotate")


def _reader_does_not_block_gc(t: Trial) -> None:
    t.emit("put", "anchor", "pinned old data")
    t.emit("rotate")
    t.emit("open_reader", 1)
    t.emit("delete", "anchor")
    _background_churn(t, 12)
    t.emit("open_reader", 2)
    t.emit("read_key", 2, "overwritten")
    t.emit("read_key", 2, "anchor")
    t.emit("close_reader", 2)
    t.settle(allow_readers=True)
    t.emit("read_key", 1, "anchor")
    t.emit("read_key", 1, "overwritten")
    t.emit("open_reader", 3)
    t.emit("read_key", 3, "overwritten")
    t.emit("read_key", 3, "anchor")
    t.emit("close_reader", 3)
    t.emit("close_reader", 1)
    t.settle()


def _silent_reader(t: Trial) -> None:
    t.emit("put", "old", "never closed")
    t.emit("rotate")
    t.emit("open_reader", 1)
    # The client is now silent (or crashed). It sends no close or heartbeat.
    t.emit("delete", "old")
    _background_churn(t, 8)
    for now in (t.lease - 1, t.lease, 2 * t.lease + 3):
        t.emit("clock", now)
        t.emit("compact_tick")
    t.settle()
    t.emit("read_key", 1, "old")
    t.emit("open_reader", 2)
    t.emit("read_key", 2, "old")
    t.emit("read_key", 2, "overwritten")


def _staggered_expiry(t: Trial) -> None:
    t.emit("put", "shared", "v1")
    t.emit("rotate")
    t.emit("open_reader", 1)
    t.emit("put", "shared", "v2")
    t.emit("rotate")
    t.emit("open_reader", 2)
    t.emit("open_reader", 3)
    t.emit("clock", t.lease - 1)
    t.emit("read_key", 2, "missing")  # A miss still keeps a reader alive.
    t.emit("close_reader", 3)  # Shared pins must outlive this close.
    t.emit("clock", t.lease)
    t.emit("read_key", 1, "shared")
    t.emit("delete", "shared")
    _background_churn(t, 4)
    t.settle(allow_readers=True)
    t.emit("read_key", 2, "shared")
    t.emit("clock", 2 * t.lease)
    t.emit("read_key", 2, "shared")
    t.emit("clock", 3 * t.lease + 1)
    t.emit("read_key", 2, "shared")
    t.settle()


def _interleave(t: Trial) -> None:
    rng = random.Random(t.random_seed)
    keys = ["", "alpha", "beta", "π", "null", "with spaces", "tab\tkey", "雪"]
    known: list[int] = []
    crashed: set[int] = set()
    for i in range(210):
        op = rng.randrange(100)
        key = rng.choice(keys)
        awake = sorted(t.readers.keys() - crashed)
        if op < 24:
            t.emit("put", key, rng.choice(["", f"v{i}", "同じ", "\x00\n", "same"]))
        elif op < 34:
            t.emit("delete", key)
        elif op < 45:
            reader = len(known) + 1
            known.append(reader)
            t.emit("open_reader", reader)
        elif op < 60:
            candidates = awake if awake and rng.randrange(4) else known
            reader = rng.choice(candidates) if candidates else 0
            if reader not in crashed or reader not in t.readers:
                t.emit("read_key", reader, key)
            else:
                t.emit("compact_tick")
        elif op < 66 and awake:
            t.emit("close_reader", rng.choice(awake))
        elif op < 73 and awake:
            # A crash isn't a signal to the compactor. Stop sending requests
            # from this client; a later probe may check that its lease is gone.
            reader = rng.choice(awake)
            crashed.add(reader)
            t.trace.append({"event": "crash_reader", "args": [reader], "time": t.now})
        elif op < 81:
            t.emit("rotate")
        elif op < 89:
            t.emit("compact_tick")
        elif op < 96:
            t.emit("clock", t.now + rng.randint(1, t.lease + 1))
        elif t.history:
            t.replay(rng.choice(t.history))
        else:
            t.emit("compact_tick")
        if i % 17 == 0:
            for reader in sorted(t.readers.keys() - crashed):
                t.emit("read_key", reader, rng.choice(keys))
    t.emit("clock", t.now + t.lease + 1)
    t.emit("rotate")
    t.settle()
    for reader in known:
        t.emit("read_key", reader, rng.choice(keys))
    t.emit("open_reader", len(known) + 1)
    for key in keys:
        t.emit("read_key", len(known) + 1, key)


Case = tuple[str, int, Callable[[Trial], None], int | None]


def _gate(binary: Path, stage: Path, cases: Iterable[Case]) -> dict:
    checks = 0
    for scenario, lease, run, random_seed in cases:
        checks += 1
        try:
            with ProcessSession([str(binary)], cwd=stage, call_timeout=3.0) as session:
                run(Trial(session, scenario, lease, random_seed))
        except Counterexample as exc:
            return {"passed": False, "checks_run": checks, "failure": str(exc), "counterexample": exc.details}
    return {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}


@register_design_kernel("rs_segmented_log_compactor")
class SegmentedLogCompactorSpec:
    name = "rs_segmented_log_compactor"

    def evaluate_module(self, candidate_module: Any, *, seed: int = 20261124) -> dict:
        raise InvalidCandidate("segmented log compactor requires a Rust workspace")

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        stage = stage.resolve()
        binary = _compile(stage)
        rng = random.Random(seed)
        return {
            "gate1_safety": _gate(binary, stage, [
                ("pinned-history", 7, _pinned_history, None),
                ("tombstone-shadow", 5, _tombstone_shadow, None),
                ("event-replay", 11, _replays, None),
            ]),
            "gate2_usability": _gate(binary, stage, [
                ("reader-does-not-block-gc", 11, _reader_does_not_block_gc, None),
            ]),
            "gate3_self_healing": _gate(binary, stage, [
                ("silent-reader", 5, _silent_reader, None),
                ("staggered-expiry", 7, _staggered_expiry, None),
            ]),
            "gate4_fuzz_interleaving": _gate(binary, stage, (
                ("random-interleaving", rng.randrange(3, 13), _interleave, rng.getrandbits(64))
                for _ in range(FUZZ_SEEDS)
            )),
        }
