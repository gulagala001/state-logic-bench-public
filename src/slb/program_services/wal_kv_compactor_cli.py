"""Black-box drills for a local segmented WAL (cf. etcd-io/etcd#11924 and #22709).

Only the CLI and ordinary filesystem effects are observed. Damage fixtures locate
bytes added by a known append, not a reference filename, manifest schema, or codec.
"""

from __future__ import annotations

import json
import os
import random
import selectors
import signal
import stat
import subprocess
import time
from pathlib import Path

from slb.program_services import register_program_service
from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext

_WIDE = 1 << 20


def _require(condition, rule: str, message: str) -> None:
    if not condition:
        raise CandidateProgramError(f"[{rule}] {message}")


def _files(root: Path) -> dict[Path, bytes]:
    files = {}
    for path in root.rglob("*"):
        if stat.S_ISREG(path.lstat().st_mode):
            files[path] = path.read_bytes()
    return files


def _bytes(files: dict[Path, bytes]) -> int:
    return sum(map(len, files.values()))


def _payload(seed: int, size: int = 1536) -> str:
    # Reproducible, distinct values: compression of repeated text must not be
    # mistaken for reclaiming superseded records.
    return random.Random(seed).randbytes(size).hex()


class _DB:
    def __init__(self, ctx: ProgramServiceContext, name: str):
        self.ctx = ctx
        self.root = ctx.workdir / name / "store"
        self.binary = ctx.build_go_binary()

    def argv(self, *command: str, limit: int = _WIDE, paused: tuple[str, int] | None = None) -> list[str]:
        argv = [str(self.binary), "--dir", str(self.root), "--segment-bytes", str(limit)]
        if paused:
            argv.extend(("--debug-pause", paused[0], "--debug-pause-ms", str(paused[1])))
        return [*argv, *command]

    def raw(self, *command: str, limit: int = _WIDE) -> subprocess.CompletedProcess[str]:
        return self.ctx.run_raw(self.argv(*command, limit=limit), timeout=8)

    @staticmethod
    def result(result: subprocess.CompletedProcess[str], command: str, rule: str):
        _require(result.returncode == 0, rule, f"{command} exited {result.returncode}: {result.stderr[-500:]}")
        if command in ("put", "del", "compact"):
            _require(not result.stdout.strip(), rule, f"{command} was not quiet on success")
            return None
        try:
            return json.loads(result.stdout)
        except (ValueError, RecursionError) as exc:
            raise CandidateProgramError(f"[{rule}] {command} did not return valid JSON") from exc

    def call(self, rule: str, *command: str, limit: int = _WIDE):
        try:
            result = self.raw(*command, limit=limit)
        except CandidateProgramError as exc:
            raise CandidateProgramError(f"[{rule}] {command[0]}: {exc}") from exc
        return self.result(result, command[0], rule)

    @staticmethod
    def rejected(result: subprocess.CompletedProcess[str], rule: str, label: str) -> None:
        _require(result.returncode > 0 and result.stderr.strip() and not result.stdout.strip(), rule,
                 f"{label}: expected nonzero exit with a diagnostic and no stdout, got exit {result.returncode}")

    def keys(self, rule: str, expected: dict[str, str]) -> None:
        actual = self.call(rule, "list")
        _require(type(actual) is dict, rule, "list did not return an object")
        if actual != expected:
            missing = sorted(expected.keys() - actual.keys())
            unexpected = sorted(actual.keys() - expected.keys())
            changed = [key for key in expected.keys() & actual.keys() if expected[key] != actual[key]]
            _require(False, rule, f"live state differs: missing={missing}, unexpected={unexpected}, "
                     f"wrong values={sorted(changed)}")

    def stats(self, rule: str, live: int) -> int:
        data = self.call(rule, "stats")
        _require(type(data) is dict and type(data.get("live_keys")) is int and data["live_keys"] == live
                 and type(data.get("segments")) is int and data["segments"] >= int(live > 0),
                 rule, "stats did not count live keys and active segments")
        return data["segments"]

    def healthy(self, rule: str) -> None:
        self.check_health(self.call(rule, "verify"), rule)

    @staticmethod
    def check_health(data, rule: str) -> None:
        _require(type(data) is dict and data.get("healthy") is True, rule, "verify did not report a healthy store")

    def start(self, *command: str, limit: int = _WIDE, paused: tuple[str, int] | None = None):
        return self.ctx.spawn(self.argv(*command, limit=limit, paused=paused))


def _paused(ctx: ProgramServiceContext, proc: subprocess.Popen[str], stage: str, rule: str) -> None:
    # Read from the pipe with a bounded wait even if the candidate emits a partial
    # line, closes stderr, never produces a marker, or exits before pausing.
    assert proc.stderr is not None
    deadline = time.monotonic() + min(6.0, ctx.remaining())
    marker = f"paused {stage}".encode()
    pending = b""
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stderr, selectors.EVENT_READ)
        while time.monotonic() < deadline and selector.select(max(0, deadline - time.monotonic())):
            chunk = os.read(proc.stderr.fileno(), 4096)
            if not chunk:
                break
            *lines, pending = (pending + chunk).split(b"\n")
            if marker in lines:
                _require(proc.poll() is None, rule, "process exited at the pause marker")
                return
            _require(len(pending) <= 8192, rule, "unterminated debug output")
    _require(False, rule, f"no live pause marker for {stage!r}")


def _finish(ctx: ProgramServiceContext, proc: subprocess.Popen[str], command: str, rule: str):
    try:
        stdout, stderr = proc.communicate(timeout=min(8.0, ctx.remaining()))
    except subprocess.TimeoutExpired as exc:
        ctx.sigkill(proc)
        raise CandidateProgramError(f"[{rule}] overlapping {command} did not finish") from exc
    return _DB.result(subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr), command, rule)


def _added_frame(db: _DB, before: dict[Path, bytes], rule: str) -> tuple[Path, bytes, bytes]:
    candidates: list[tuple[Path, bytes, bytes]] = []
    for path, data in _files(db.root).items():
        prefix = before.get(path)
        if prefix and data.startswith(prefix) and len(prefix) < len(data):
            candidates.append((path, prefix, data[len(prefix):]))
    _require(bool(candidates), rule, "put did not append a record to the existing active segment")
    # In setups with counters/metadata alongside the WAL, the controlled large
    # value makes the data append the largest prefix-preserving change.
    return max(candidates, key=lambda row: len(row[2]))


def _flip_payload(frame: bytes, value: str, *, before: int | None = None) -> bytes:
    # Prefer a printable-byte substitution when there is a literal payload: it
    # remains a valid key/value encoding but invalidates the CRC. Otherwise use
    # an interior byte (no assumptions on encoding or CRC location).
    end = len(frame) if before is None else before
    position = frame.find(value[:24].encode(), 0, end)
    if position < 0:
        position = min(end - 1, len(frame) // 3)
    old = frame[position]
    replacement = (ord("A") if old != ord("A") else ord("B")) if 32 <= old <= 126 else old ^ 1
    return frame[:position] + bytes([replacement]) + frame[position + 1:]


def _overwrite(path: Path, data: bytes) -> None:
    with path.open("wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


class _WALKVCompactorCLI:
    name = "wal_kv_compactor_cli"
    max_in_flight = 8
    crash_scenarios = ("append", "compact-data", "compact-publish", "compact-reclaim", "locked")

    def functional(self, ctx: ProgramServiceContext) -> None:
        db = _DB(ctx, "functional")
        rule = "kv_round_trip"
        db.keys(rule, {})
        db.healthy(rule)
        db.stats(rule, 0)
        db.rejected(db.raw("get", "not-here"), rule, "missing get")
        db.rejected(db.raw("put", "incomplete"), rule, "invalid operands")
        key = "clé/雪\nsection ▸"
        value = "spaces \t and quotes \" and \\ and 😀\n"
        db.call(rule, "put", key, value)
        db.call(rule, "put", "empty value", "")
        _require(db.call(rule, "get", key) == value, rule, "get changed the value")
        _require(db.call(rule, "get", "empty value") == "", rule, "get lost an empty value")
        db.call(rule, "del", "absent")
        db.keys(rule, {key: value, "empty value": ""})
        ctx.checkpoint(rule)

        rule = "rotation"
        packed = _DB(ctx, "packed")
        small = {f"small-{i}": f"value-{i}" for i in range(3)}
        for k, v in small.items():
            packed.call(rule, "put", k, v)
        _require(packed.stats(rule, len(small)) == 1, rule, "small appends should share the active segment")
        packed.keys(rule, small)

        rotating = _DB(ctx, "rotate")
        oversized = {f"big-{i}": _payload(i, 500 + i) for i in range(4)}
        for i, (k, v) in enumerate(oversized.items(), 1):
            rotating.call(rule, "put", k, v, limit=3)
            _require(rotating.stats(rule, i) == i, rule, "each oversized record needs its own segment")
        _require(sum(len(data) >= 500 for data in _files(rotating.root).values()) >= len(oversized),
                 rule, "reported rotation did not produce separate WAL files")
        rotating.call(rule, "del", "never-existed", limit=3)
        _require(rotating.stats(rule, len(oversized)) == len(oversized) + 1, rule,
                 "a deletion must be logged even for an absent key")
        rotating.keys(rule, oversized)
        rotating.healthy(rule)
        ctx.checkpoint(rule)

        rule = "compaction_state"
        db.call(rule, "put", "retired", "old", limit=3)
        db.call(rule, "put", key, "new", limit=3)
        db.call(rule, "del", "retired", limit=3)
        db.call(rule, "del", "empty value", limit=3)
        db.call(rule, "put", "empty value", "", limit=3)
        expected = {key: "new", "empty value": ""}
        db.keys(rule, expected)
        db.call(rule, "compact")
        db.keys(rule, expected)
        db.rejected(db.raw("get", "retired"), rule, "deleted key after compaction")
        db.healthy(rule)
        db.call(rule, "put", "retired", "freshly recreated")
        db.call(rule, "del", key)
        db.call(rule, "compact")
        db.keys(rule, {"retired": "freshly recreated", "empty value": ""})
        db.call(rule, "del", "retired")
        db.call(rule, "del", "empty value")
        db.call(rule, "compact")
        db.keys(rule, {})
        db.healthy(rule)
        db.call(rule, "put", "after empty compaction", value)
        db.keys(rule, {"after empty compaction": value})
        ctx.checkpoint(rule)

        rule = "reclamation"
        history = _DB(ctx, "history")
        for n in range(16):
            history.call(rule, "put", "frequently updated", _payload(500 + n), limit=4800)
            history.call(rule, "put", "single use", _payload(700 + n), limit=4800)
            history.call(rule, "del", "single use", limit=4800)
        history.call(rule, "put", "kept empty", "")
        live = {"frequently updated": _payload(515), "kept empty": ""}
        history.keys(rule, live)
        old_count = history.stats(rule, len(live))
        before = _bytes(_files(history.root))
        history.call(rule, "compact")
        history.keys(rule, live)
        history.healthy(rule)
        _require(history.stats(rule, len(live)) < old_count and _bytes(_files(history.root)) < before // 3,
                 rule, "compaction retained obsolete segments or record history")
        # Large, distinct keys make retaining even tombstone-only history
        # visible independently of what the candidate reports in stats.
        tombstones = _DB(ctx, "tombstones")
        tombstones.call(rule, "compact")
        empty_size = _bytes(_files(tombstones.root))
        for n in range(12):
            tombstones.call(rule, "del", _payload(910 + n, 700), limit=4096)
        tombstones.call(rule, "compact")
        tombstones.keys(rule, {})
        tombstones.healthy(rule)
        _require(_bytes(_files(tombstones.root)) <= empty_size + 2048,
                 rule, "compaction did not remove tombstone-only history")
        ctx.checkpoint(rule)

        rule = "crc_integrity"
        for sealed in (False, True):
            damaged = _DB(ctx, f"crc-{sealed}")
            damaged.call(rule, "put", "prefix", "must survive")
            before_files = _files(damaged.root)
            marker = _payload(819, 2200)
            damaged.call(rule, "put", "checksummed", marker)
            path, prefix, frame = _added_frame(damaged, before_files, rule)
            expected = {"prefix": "must survive", "checksummed": marker}
            if sealed:
                damaged.call(rule, "put", "later segment", "also survives", limit=3)
                expected["later segment"] = "also survives"
            # Rotation may append a seal to the same file. Mutate only the
            # controlled record and keep the seal (if any) for restoration.
            intact = path.read_bytes()
            _require(intact.startswith(prefix + frame), rule, "rotation rewrote the existing WAL records")
            bad = prefix + _flip_payload(frame, marker) + intact[len(prefix) + len(frame):]
            _overwrite(path, bad)
            label = "sealed segment" if sealed else "complete active record"
            damaged.rejected(damaged.raw("verify"), rule, f"verify on corrupted {label}")
            damaged.rejected(damaged.raw("list"), rule, f"list on corrupted {label}")
            damaged.rejected(damaged.raw("put", "unsafe new write", "value"), rule, f"put on corrupted {label}")
            damaged.rejected(damaged.raw("compact"), rule, f"compact on corrupted {label}")
            _require(path.is_file() and path.read_bytes() == bad, rule, "corruption was silently discarded")
            if sealed:
                _overwrite(path, prefix)
                damaged.rejected(damaged.raw("verify"), rule, "verify on a truncated sealed segment")
                _require(path.is_file() and path.read_bytes() == prefix, rule,
                         "verify changed a truncated sealed segment")
            _overwrite(path, intact)
            damaged.healthy(rule)
            damaged.keys(rule, expected)
        ctx.checkpoint(rule)

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        db = _DB(ctx, "parallel")
        rule = "acknowledged_writes"
        expected = {"anchor": "unchanged ▸"}
        db.call(rule, "put", "anchor", expected["anchor"])
        for key in ("retire-a", "retire-b", "retire-c"):
            db.call(rule, "put", key, "old value")
        db.call(rule, "del", "retire-c")

        def wave(operations: list[tuple[str, ...]], *, limit: int = _WIDE) -> None:
            pending = [(op, db.start(*op, limit=limit)) for op in operations]
            for op, proc in pending:
                result = _finish(ctx, proc, op[0], rule)
                if op[0] == "put":
                    expected[op[1]] = op[2]
                elif op[0] == "del":
                    expected.pop(op[1], None)
                elif op[0] == "verify":
                    db.check_health(result, rule)
                elif op[0] == "get":
                    _require(result == expected["anchor"], rule, "reader lost the immutable anchor")

        compact = db.start("compact", paused=("compact-publish", 900))
        _paused(ctx, compact, "compact-publish", rule)
        wave([("put", "write-a", "first"), ("put", "write-b", "second"), ("del", "retire-a"),
              ("del", "retire-b"), ("get", "anchor"), ("verify",), ("put", "write-c", "third")])
        _finish(ctx, compact, "compact", rule)
        db.keys(rule, expected)
        db.healthy(rule)
        ctx.checkpoint("publication_race")

        for batch in range(3):
            wave([("put", f"writer-{batch}-{i}", _payload(1000 + batch * 8 + i, 420)) for i in range(8)],
                 limit=1000)
            db.keys(rule, expected)
        db.healthy(rule)
        ctx.checkpoint("rotating_writers")

        for batch in range(3):
            wave([("compact",), ("put", f"new-{batch}", _payload(2100 + batch)),
                  ("del", f"writer-{batch}-1"), ("get", "anchor"), ("compact",),
                  ("put", f"replacement-{batch}", ""), ("verify",), ("del", f"writer-{batch}-5")],
                 limit=1100)
            db.keys(rule, expected)
        db.stats(rule, len(expected))
        db.healthy(rule)
        ctx.checkpoint("competing_compactors")

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        interruptions: dict[str, int] = {}
        ctx.details["interruptions"] = interruptions
        for stage in self.crash_scenarios:
            db = _DB(ctx, f"crash-{stage}")
            expected = {"anchor": "keep this", "updated": _payload(10), "empty": ""}
            db.call(stage, "put", "anchor", expected["anchor"], limit=1500)
            for i in range(6):
                db.call(stage, "put", "updated", _payload(50 + i), limit=1500)
            db.call(stage, "put", "deleted", _payload(90), limit=1500)
            db.call(stage, "del", "deleted", limit=1500)
            db.call(stage, "put", "updated", expected["updated"], limit=1500)
            db.call(stage, "put", "empty", "")
            db.keys(stage, expected)
            segments = db.stats(stage, len(expected))
            before = _files(db.root)

            op = ("put", "deleted", _payload(95, 2500)) if stage in ("append", "locked") else ("compact",)
            proc = db.start(*op, paused=(stage, 12_000))
            _paused(ctx, proc, stage, stage)
            during = _files(db.root)
            if stage == "append":
                _added_frame(db, before, stage)
            elif stage.startswith("compact-"):
                _require(any(data and before.get(path) != data for path, data in during.items()), stage,
                         "no filesystem work was visible at the compaction pause")
            _require(ctx.sigkill(proc) and proc.returncode == -signal.SIGKILL, stage,
                     "did not observe termination by real SIGKILL")
            proc.communicate()
            interruptions[stage] = proc.returncode

            db.healthy(stage)
            db.keys(stage, expected)
            db.rejected(db.raw("get", "deleted"), stage, "deleted key after SIGKILL")
            after = _files(db.root)
            recovered_segments = db.stats(stage, len(expected))
            if stage == "compact-reclaim":
                _require(recovered_segments < segments and _bytes(after) < _bytes(before) // 2, stage,
                         "restart did not retain the published replacement and reclaim superseded files")
            elif stage in ("compact-data", "compact-publish"):
                _require(recovered_segments == segments, stage, "manifest switched before publication")
                abandoned = [path for path, data in during.items()
                             if data and path not in before and after.get(path) == data]
                _require(not abandoned, stage, "restart left staged compaction files in the store")
            elif stage == "append":
                _require(_bytes(after) < _bytes(during), stage, "restart did not discard the partial append")

            db.call(stage, "put", "after crash", "writer made progress")
            expected["after crash"] = "writer made progress"
            db.call(stage, "compact")
            db.healthy(stage)
            db.keys(stage, expected)
            ctx.checkpoint(stage)

        repairs = []
        ctx.details["tail_repairs"] = repairs
        for variant in ("truncated", "damaged-half-frame"):
            self._repair_tail(ctx, variant)
            repairs.append(variant)

    @staticmethod
    def _repair_tail(ctx: ProgramServiceContext, variant: str) -> None:
        rule = f"tail_{variant}"
        db = _DB(ctx, rule)
        db.call(rule, "put", "sealed", "durable", limit=3)
        db.call(rule, "put", "kept", "latest", limit=3)
        db.call(rule, "put", "deleted", "old")
        db.call(rule, "del", "deleted")
        before = _files(db.root)

        # Use a valid append only as a frame generator. The fixture models an
        # interruption of this last write, not of the acknowledged prefix.
        value = _payload(44, 3500)
        db.call(rule, "put", "deleted", value)
        path, prefix, frame = _added_frame(db, before, rule)
        midpoint = len(frame) // 2
        if variant == "damaged-half-frame":
            frame = _flip_payload(frame, value, before=midpoint)
        torn = prefix + frame[:midpoint]
        _overwrite(path, torn)
        baseline = {"sealed": "durable", "kept": "latest"}
        db.healthy(rule)
        db.keys(rule, baseline)
        db.rejected(db.raw("get", "deleted"), rule, "interrupted tail restored a deleted key")
        _require(not path.exists() or path.read_bytes() != torn, rule, "the torn tail was not removed from disk")
        db.call(rule, "put", "after repair", "appended in the repaired segment")
        db.call(rule, "put", "rotation", "sealed the repaired segment", limit=3)
        baseline.update({"after repair": "appended in the repaired segment", "rotation": "sealed the repaired segment"})
        db.healthy(rule)
        db.keys(rule, baseline)
        db.call(rule, "compact")
        db.healthy(rule)
        db.keys(rule, baseline)


register_program_service(_WALKVCompactorCLI())
