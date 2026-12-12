"""Black-box oracle for MVCC, scheduling and async SST publication.

The Rust host simulates physical effects. The independent Python model records
only committed writes, client activity and the host's observable file/job IDs;
it never consults candidate control state or assumes a particular LSM layout.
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

FUZZ_SEEDS = 24
Record = tuple[int, str, str | None]
SeedTable = tuple[int, tuple[Record, ...]]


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
    toolchain = subprocess.run([rustc, "--version"], cwd=stage, env=env, capture_output=True, timeout=15)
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
        result = subprocess.run([rustc, "--edition=2024", *args], cwd=stage, env=env, capture_output=True, timeout=15)
        if result.returncode:
            diagnostic = result.stderr.decode(errors="replace").strip()
            raise InvalidCandidate(f"rustc failed (status {result.returncode}): {diagnostic}")
    return binary


def _hex(text: str | None) -> str:
    return "~" if text is None else text.encode().hex() or "-"


def _decode(token: str | None) -> str | None:
    return None if token is None else "" if token == "-" else bytes.fromhex(token).decode()


def _fixture(*tables: tuple[int, str, str | None]) -> tuple[SeedTable, ...]:
    return tuple((level, ((i, key, value),)) for i, (level, key, value) in enumerate(tables, 1))


@dataclass(frozen=True)
class File:
    level: int
    records: tuple[Record, ...]


@dataclass(frozen=True)
class Work:
    inputs: frozenset[int]
    level: int
    keep: frozenset[int]
    span: tuple[str, str]


@dataclass
class Snapshot:
    cut: int
    used: int


class Counterexample(AssertionError):
    def __init__(self, failure: str, details: dict[str, Any]):
        super().__init__(failure)
        self.details = dict(details, code=failure)


def _overlap(left: tuple[str, str], right: tuple[str, str]) -> bool:
    return left[0] <= right[1] and right[0] <= left[1]


class Trial:
    def __init__(
        self, session: ProcessSession, scenario: str, seed: int | None,
        *, capacity: int = 6, slots: int = 2, idle: int = 11,
        tables: tuple[SeedTable, ...] = (),
    ):
        self.session, self.scenario, self.seed = session, scenario, seed
        self.capacity, self.slots, self.idle = capacity, slots, idle
        self.now = 0
        self.history: dict[str, list[Record]] = {}
        self.snapshots: dict[int, Snapshot] = {}
        self.jobs: dict[int, Work] = {}
        self.receipts: dict[int, tuple[int | None, bool]] = {}
        self.trace: list[str] = []
        for _, records in tables:
            for row in records:
                self.history.setdefault(row[1], []).append(row)
        self.seq = max((r[0] for versions in self.history.values() for r in versions), default=0)
        for versions in self.history.values():
            versions.sort()
        tokens = [f"init {capacity} {slots} {idle}"]
        for level, records in tables:
            tokens.append(f"{level}:" + ";".join(f"{seq},{_hex(k)},{_hex(v)}" for seq, k, v in records))
        response = self._call(" ".join(tokens))
        self.files = self._files(response)
        self.visible: set[int] = set(response["manifest"])
        self.running: set[int] = set(response["running"])
        self.require(not response["violations"], "invalid_world_effect", effects=response["violations"])
        self._views()

    def _call(self, line: str) -> dict[str, Any]:
        self.trace.append(line)
        return self.session.call({"cmd": line})

    def require(self, condition: bool, failure: str, **details: Any) -> None:
        if not condition:
            raise Counterexample(failure, dict(
                scenario=self.scenario, seed=self.seed, step=len(self.trace) - 1,
                init=self.trace[0], trace=self.trace[-24:], **details,
            ))

    @staticmethod
    def _files(response: dict[str, Any]) -> dict[int, File]:
        return {
            file: File(level, tuple((s, _decode(k), _decode(v)) for s, k, v in records))
            for file, level, records in response["files"]
        }

    @property
    def l0(self) -> int:
        return sum(self.files[f].level == 0 for f in self.visible)

    def expected(self, key: str, cut: int) -> str | None:
        return next((v for s, _, v in reversed(self.history.get(key, ())) if s <= cut), None)

    def _views(self) -> None:
        physical: dict[str, dict[int, str | None]] = {}
        for f in self.visible:
            for seq, key, value in self.files[f].records:
                physical.setdefault(key, {})[seq] = value
        for key in sorted(self.history.keys() | physical.keys()):
            versions = physical.get(key, {})
            for token, cut in [(None, self.seq), *((s, snap.cut) for s, snap in self.snapshots.items())]:
                seq = max((s for s in versions if s <= cut), default=0)
                expected, actual = self.expected(key, cut), versions.get(seq)
                failure = ("tombstone_resurrection" if expected is None and actual is not None
                           else "snapshot_history_lost" if token is not None else "latest_view_corrupted")
                self.require(expected == actual, failure, key=key, snapshot=token,
                             cut=cut, expected=expected, actual=actual)

    def event(self, op: str, *args: Any) -> dict[str, Any]:
        before = {f: self.files[f] for f in self.visible}
        old_running = self.running.copy()
        seq, l0 = self.seq, self.l0
        r = self._call(" ".join(map(str, (op, *args))))
        reply = r["reply"]
        receipt = r["receipt"]
        for remove, add in r["edits"]:
            self.require(receipt is not None, "manifest_edit_without_receipt", remove=remove, add=add)
            job, output, ok = receipt
            self.require(job in old_running, "stale_publication", job=job, output=output)
            self.require(ok, "failed_publication", job=job, output=output)
            work = self.jobs[job]
            self.require(set(remove) == work.inputs and len(remove) == len(work.inputs)
                         and work.inputs <= before.keys() and add == output,
                         "wrong_publication", job=job, inputs=sorted(work.inputs), remove=remove, add=add, output=output)
            self.require(output is not None or not work.keep,
                         "missing_output_publication", job=job)
        self.require(len(r["edits"]) <= 1, "duplicate_publication")
        self.require(not r["violations"], "invalid_world_effect", effects=r["violations"])
        self.files = self._files(r)
        self.visible = set(r["manifest"])
        self.require(self.visible <= self.files.keys(), "missing_manifest_file")
        self.running = set(r["running"])
        self.require(len(self.running) <= self.slots, "worker_capacity_exceeded")
        if op == "clock":
            self.now = args[0]
            for token in list(self.snapshots):
                if self.now - self.snapshots[token].used >= self.idle:
                    del self.snapshots[token]
        self.require(r["now"] == self.now, "bridge_clock_mismatch")
        if op == "write":
            key, value = map(lambda t: None if t == "~" else _decode(t), args)
            if l0 == self.capacity:
                self.require(reply == ["busy"] and r["seq"] == seq, "missing_backpressure", l0=l0, reply=reply)
            else:
                self.require(reply == ["written"] and r["seq"] == seq + 1, "healthy_write_blocked", l0=l0, reply=reply)
                self.seq += 1
                self.history.setdefault(key, []).append((self.seq, key, value))
        else:
            self.require(r["seq"] == seq, "unexpected_write", operation=op)
        self.require(self.l0 <= self.capacity, "flush_capacity_exceeded", l0=self.l0)

        pool = before | {f: self.files[f] for f in self.visible}
        for job, level, inputs, keep in r["starts"]:
            self.require(job not in self.jobs and set(inputs) <= pool.keys(), "bad_dispatch", job=job)
            keys = [key for f in inputs for _, key, _ in pool[f].records]
            self.require(bool(keys), "empty_dispatch", job=job)
            self.jobs[job] = Work(frozenset(inputs), level, frozenset(keep), (min(keys), max(keys)))
        if receipt is not None:
            job, output, ok = receipt
            self.receipts[job] = (output, ok)
        active = sorted(self.running)
        for i, job in enumerate(active):
            work = self.jobs[job]
            self.require(work.inputs <= self.visible, "running_input_removed", job=job)
            for other in active[:i]:
                self.require(not _overlap(work.span, self.jobs[other].span),
                             "overlapping_compactions", jobs=[other, job])
        if op == "cancel" and args[0] in old_running:
            self.require(args[0] not in self.running, "cancel_ignored", job=args[0])
        if op == "open":
            token = args[0]
            self.require(reply == ["opened"], "healthy_snapshot_blocked", reply=reply)
            self.snapshots[token] = Snapshot(self.seq, self.now)
        elif op == "read":
            token, hexkey = args
            key = _decode(hexkey)
            if token and token not in self.snapshots:
                self.require(reply == ["gone"], "expired_snapshot_visible", snapshot=token, reply=reply)
            else:
                cut = self.seq
                if token:
                    self.snapshots[token].used = self.now
                    cut = self.snapshots[token].cut
                value = self.expected(key, cut)
                expected_reply = ["value", None if value is None else _hex(value)]
                self.require(reply == expected_reply, "wrong_read", snapshot=token, key=key,
                             expected=expected_reply, actual=reply)
        elif op == "renew" and args[0] in self.snapshots:
            self.snapshots[args[0]].used = self.now
        elif op == "close":
            self.snapshots.pop(args[0], None)
        self._views()
        return r

    def write(self, key: str, value: str | None) -> None:
        self.event("write", _hex(key), _hex(value))

    def read(self, key: str, token: int = 0) -> None:
        self.event("read", token, _hex(key))

    def maintain(self, span: tuple[str, str] | None = None) -> None:
        self.event("maintain", *map(_hex, span or ()))

    def tick(self, delta: int) -> None:
        self.event("clock", self.now + delta)

    def finish(self, job: int, *, ok: bool = True, materialize: bool = True) -> int | None:
        return self.event("finish", job, int(ok), int(materialize))["receipt"][1]

    def replay(self, job: int) -> None:
        output, ok = self.receipts[job]
        self.event("replay", job, output or 0, int(ok))

    def settle(self, beats: int = 14) -> None:
        # Allow deferred cleanup/backlog service; no assumptions about exact dispatch call.
        for _ in range(beats):
            self.maintain()
            for job in sorted(self.running):
                self.finish(job)
        self.require(not self.running, "maintenance_did_not_settle", active=sorted(self.running))
        self.require(self.files.keys() == self.visible, "orphan_file_leaked",
                     orphan=sorted(self.files.keys() - self.visible))

    def reclaimed(self) -> None:
        # Reclaim obsolete history and any tombstone whose shadow is gone, not
        # a particular file topology. A single visible value can satisfy many cuts.
        needed = set()
        for key, versions in self.history.items():
            for cut in [self.seq, *(snap.cut for snap in self.snapshots.values())]:
                row = next((r for r in reversed(versions) if r[0] <= cut), None)
                if row and row[2] is not None:
                    needed.add(row)
                elif row and any(r[1] == key and r[0] < row[0] for r in needed):
                    needed.add(row)
        records = [row for f in self.visible for row in self.files[f].records]
        if not self.snapshots:
            self.require(len(records) == len(needed) and all(v is not None for _, _, v in records),
                         "obsolete_history_retained", physical=len(records), needed=len(needed))
        else:
            # Bound excess rewrite amplification with pins. Different policies may
            # leave differing tombstones (e.g. where multiple cuts see absence).
            tombstones = {(s, key) for s, key, v in records if v is None}
            live_rows = [row for row in records if row[2] is not None]
            self.require(len(live_rows) <= sum(v is not None for _, _, v in needed)
                         and len(tombstones) <= len(self.history) * (len(self.snapshots) + 1)
                         and len(tombstones) + len(live_rows) == len(records),
                         "pinned_history_amplification", physical=len(records), needed_live=len(needed))


def _pinned_history(t: Trial) -> None:
    t.write("cart", "v1")
    t.event("open", 101)
    t.write("cart", "v2")
    t.event("open", 102)
    t.write("cart", "v3")
    t.maintain()
    t.require(bool(t.running), "no_mvcc_maintenance")
    # Another cut opens and a foreground write commits while inputs are in flight.
    t.event("open", 103)
    t.write("cart", "v4")
    t.settle()
    for token in (101, 102, 103, 0):
        t.read("cart", token)
    t.reclaimed()
    for token in (101, 102, 103):
        t.event("close", token)
    t.settle()
    t.reclaimed()


def _tombstone_shadow(t: Trial) -> None:
    # Two deep SSTs overlap the shallow key. A different key shares a deep SST.
    t.event("open", 201)
    t.write("cart", None)
    t.event("open", 202)
    t.maintain(("cart", "cart"))
    t.require(bool(t.running), "no_tombstone_maintenance")
    t.settle()
    for token in (201, 202, 0):
        t.read("cart", token)
    t.read("cart/side")
    t.write("cart", "recreated")
    t.settle()
    for token in (202, 201, 0):
        t.read("cart", token)
    t.event("close", 201)
    t.event("close", 202)
    t.write("cart", None)
    t.settle()
    t.reclaimed()


def _cancel_replacement(t: Trial) -> None:
    t.write("acct", "before")
    t.event("open", 301)
    t.write("acct", "pending")
    t.maintain()
    t.require(bool(t.running), "no_job_to_cancel")
    old = min(t.running)
    t.event("cancel", old)
    t.write("acct", "committed after cancel")
    t.maintain(("acct", "acct"))
    t.require(bool(t.running), "replacement_not_dispatched")
    for job in sorted(t.running):
        t.finish(job)
        t.replay(job)  # May name an installed output; never unlink it as an orphan.
    t.settle()
    late = t.finish(old)
    t.require(late is not None, "fault_did_not_materialize", job=old)
    t.replay(old)
    t.read("acct", 301)
    t.read("acct")
    t.settle()
    t.event("close", 301)
    t.settle()
    t.reclaimed()


def _independent_progress(t: Trial) -> None:
    t.event("open", 401)
    t.maintain()
    t.maintain()
    t.require(len(t.running) == 2, "independent_ranges_serialized", active=sorted(t.running))
    slow, fast = sorted(t.running)
    t.write("middle", "new")
    t.write("middle", "newer")
    t.require(t.l0 == t.capacity, "fixture_did_not_fill_l0", l0=t.l0)
    for attempt in range(3):
        t.write("middle", f"must stall {attempt}")
        t.read("z", 401)
        t.read("middle")
    t.finish(fast)
    t.require(slow in t.running, "independent_work_disrupted", job=slow)
    t.require(t.l0 < t.capacity, "successful_merge_did_not_relieve_stall")
    t.write("middle", "admitted again")
    t.read("middle", 401)
    t.read("middle")
    t.settle()
    t.event("close", 401)
    t.settle()
    t.reclaimed()


def _urgent_priority(t: Trial) -> None:
    t.maintain()
    t.maintain()
    t.require(len(t.running) == 2, "independent_ranges_serialized", active=sorted(t.running))
    old = t.running.copy()
    t.write("mid/urgent", "first")
    t.write("mid/urgent", "second")
    span = ("mid/", "mid/zz")
    for _ in range(2):
        t.maintain(span)
    urgent = [j for j in t.running - old if _overlap(t.jobs[j].span, span)]
    t.require(bool(urgent), "urgent_range_starved", active=sorted(t.running))
    t.require(bool(t.running & old), "urgent_request_disrupted_all_ranges")
    for old_job in sorted(old - t.running):
        t.finish(old_job)
        t.replay(old_job)
    for job in urgent:
        t.finish(job)
    t.settle()
    t.reclaimed()


def _silent_and_active_views(t: Trial) -> None:
    t.write("historical", "only silent sees this")
    t.event("open", 501)  # Never used by its disconnected owner again.
    t.write("historical", "active sees this")
    t.event("open", 502)  # Activity comes only from reads.
    t.event("open", 503)  # Activity comes only from renewal.
    t.write("historical", None)
    for i in range(5):
        t.tick(t.idle - 1)
        t.read("historical", 502)
        t.event("renew", 503)
        t.write("unrelated/雪", f"obsolete-{i}")
        t.write("unrelated/雪", f"winner-{i}")
        t.settle()
    # Check the actual rewrite debt before poking the silent handle.
    t.reclaimed()
    t.read("historical", 501)
    t.read("historical", 503)
    t.tick(t.idle * 5)
    t.read("historical", 502)
    t.read("historical", 503)
    t.settle()
    t.reclaimed()


def _failed_output(t: Trial) -> None:
    t.write("one", "first")
    t.event("open", 601)
    t.write("one", "second")
    t.maintain()
    t.require(bool(t.running), "no_job_for_fault")
    failed = min(t.running)
    partial = t.finish(failed, ok=False)
    t.require(partial is not None, "fault_did_not_materialize", job=failed)
    t.replay(failed)
    t.read("one", 601)
    t.read("one")
    t.event("close", 601)
    t.settle()
    t.reclaimed()
    t.write("one", "third")
    t.maintain()
    t.require(bool(t.running), "failure_left_worker_fenced")
    # A failed retry need not have allocated an output at all.
    t.finish(min(t.running), ok=False, materialize=False)
    t.settle()
    t.reclaimed()


def _interleave(t: Trial) -> None:
    rng = random.Random(t.seed)
    keys = ["", "a", "a/1", "middle", "za", "雪", "💧"]
    handles: list[int] = []
    late: set[int] = set()
    for i in range(140):
        op = rng.randrange(100)
        key = rng.choice(keys)
        old = t.running.copy()
        if op < 27:
            t.write(key, None if rng.randrange(4) == 0 else rng.choice(["", f"提交 {i} 🌲"]))
        elif op < 35:
            handles.append(i + 1)
            t.event("open", i + 1)
        elif op < 51:
            t.read(key, rng.choice([0, 999_999, *handles]))
        elif op < 59 and handles:
            t.event(rng.choice(["renew", "close"]), rng.choice(handles))
        elif op < 66:
            t.tick(rng.randrange(t.idle + 3))
        elif op < 78:
            t.maintain(None if rng.randrange(3) else (key, key))
        elif op < 87 and old:
            job = rng.choice(sorted(old))
            t.event("cancel", job)
        elif op < 96 and (old or late):
            job = rng.choice(sorted(old | late))
            if rng.randrange(5) == 0:
                t.finish(job, ok=False, materialize=bool(rng.randrange(2)))
            else:
                t.finish(job)
        elif t.receipts:
            t.replay(rng.choice(sorted(t.receipts)))
        else:
            t.maintain()
        late.update(old - t.running - t.receipts.keys())
        late.difference_update(t.receipts)
    t.tick(t.idle + 1)
    t.settle(beats=24)
    for job in sorted(late):
        t.finish(job, ok=bool(rng.randrange(2)))
        t.replay(job)
    t.settle(beats=20)
    t.reclaimed()
    for key in keys:
        t.read(key)
    for token in handles:
        t.read(rng.choice(keys), token)


@dataclass(frozen=True)
class Case:
    name: str
    run: Callable[[Trial], None]
    seed: int | None = None
    capacity: int = 6
    slots: int = 2
    idle: int = 11
    tables: tuple[SeedTable, ...] = ()


def _gate(binary: Path, stage: Path, cases: Iterable[Case]) -> dict:
    checks = 0
    for case in cases:
        checks += 1
        try:
            with ProcessSession([str(binary)], cwd=stage, call_timeout=10.0) as session:
                case.run(Trial(session, case.name, case.seed, capacity=case.capacity,
                               slots=case.slots, idle=case.idle, tables=case.tables))
        except Counterexample as exc:
            return {"passed": False, "checks_run": checks, "failure": str(exc), "counterexample": exc.details}
    return {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}


@register_design_kernel("rs_lsm_mvcc_compaction")
class LsmMvccCompactionSpec:
    name = "rs_lsm_mvcc_compaction"

    def evaluate_module(self, candidate_module: Any, *, seed: int = 20261124) -> dict:
        raise InvalidCandidate("LSM MVCC compaction requires a Rust workspace")

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        stage = stage.resolve()
        binary = _compile(stage)
        rng = random.Random(seed)
        disjoint = _fixture((0, "a", "a0"), (0, "a", "a1"), (0, "z", "z0"), (0, "z", "z1"))
        return {
            "gate1_safety": _gate(binary, stage, [
                Case("pinned-history", _pinned_history),
                Case("tombstone-shadow", _tombstone_shadow, tables=(
                    (3, ((1, "cart", "old"), (2, "cart/side", "other"))),
                    (2, ((3, "cart", "newer old"),)),
                )),
                Case("cancel-replacement", _cancel_replacement),
            ]),
            "gate2_usability": _gate(binary, stage, [
                Case("independent-progress", _independent_progress, tables=disjoint),
                Case("urgent-priority", _urgent_priority, tables=disjoint),
            ]),
            "gate3_self_healing": _gate(binary, stage, [
                Case("failed-output", _failed_output, slots=1),
                Case("silent-and-active-views", _silent_and_active_views, idle=7),
            ]),
            "gate4_fuzz_interleaving": _gate(binary, stage, (
                Case("random-interleaving", _interleave, seed=rng.getrandbits(64),
                     capacity=rng.randint(4, 8), slots=rng.randint(1, 3), idle=rng.randint(4, 17),
                     tables=_fixture((3, "a", "old"), (2, "a/1", "low"), (3, "雪", "deep")))
                for _ in range(FUZZ_SEEDS)
            )),
        }
