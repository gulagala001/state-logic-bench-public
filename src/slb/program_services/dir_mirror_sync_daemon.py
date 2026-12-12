"""Black-box checks for the Go directory mirror CLI.

Only published trees, command results, and the documented debug markers are
observed. In particular, the driver does not infer a commit from a lockfile,
metadata schema, staging location, conflict filename, or choice of winner.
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
from contextlib import closing
from pathlib import Path

from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext

from . import register_program_service

_WRITE = b"mirror-sync: write paused\n"
_PUBLISH = b"mirror-sync: publish paused\n"
_PAUSE_MS = 2500


def _require(condition, message: str) -> None:
    if not condition:
        raise CandidateProgramError(message)


def _write(root: Path, name: str, data: bytes) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _probe(path: Path, where: str) -> bytes | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    _require(stat.S_ISREG(mode), f"{where}: not a regular file: {path.name}")
    return path.read_bytes()


def _tree(root: Path) -> dict[str, bytes]:
    _require(root.is_dir() and not root.is_symlink(), f"missing real mirror root: {root.name}")
    result = {}

    def visit(folder):
        with os.scandir(folder) as children:
            for entry in children:
                path = Path(entry.path)
                rel = path.relative_to(root).as_posix()
                if entry.is_dir(follow_symlinks=False):
                    visit(path)
                elif entry.is_file(follow_symlinks=False):
                    result[rel] = path.read_bytes()
                else:
                    raise CandidateProgramError(f"unexpected non-regular entry in {root.name}: {rel}")

    visit(root)
    return result


def _relative(name) -> bool:
    return (isinstance(name, str) and "\x00" not in name
            and all(part not in ("", ".", "..") for part in name.split("/")))


class _Mirror:
    def __init__(self, ctx: ProgramServiceContext, name: str):
        self.ctx = ctx
        self.bin = ctx.build_go_binary()
        self.base = ctx.workdir / name
        self.left, self.right, self.meta = (self.base / label for label in ("left root", "right root", "metadata"))
        for directory in (self.left, self.right, self.meta):
            directory.mkdir(parents=True)

    def args(self, command, *, pause=None, roots=None):
        left, right, meta = (self.left, self.right, self.meta) if roots is None else roots
        flags = [str(self.bin), "--left", str(left), "--right", str(right), "--meta", str(meta)]
        if pause is not None:
            flags.extend(("--debug-pause-ms", str(pause)))
        return [*flags, command]

    def raw(self, command, **kwargs):
        result = self.ctx.run_raw(self.args(command, **kwargs), timeout=10)
        if "pause" not in kwargs:
            _require(not ({_WRITE.decode(), _PUBLISH.decode()} & set(result.stderr.splitlines(keepends=True))),
                     f"{command}: debug marker without a debug request")
        return result

    @staticmethod
    def ok(result):
        _require(result.returncode == 0,
                 f"{result.args[-1]} failed (exit {result.returncode}): {result.stderr[-1000:]}")
        return result.stdout

    @staticmethod
    def rejected(result, reason):
        _require(result.returncode > 0 and bool(result.stderr.strip()),
                 f"{reason}: expected nonzero exit and an error on stderr (exit {result.returncode})")

    def call(self, command):
        return self.ok(self.raw(command))

    @classmethod
    def object(cls, result):
        out = cls.ok(result)
        try:
            view = json.loads(out)
        except ValueError as exc:
            raise CandidateProgramError(f"{result.args[-1]}: expected one JSON object: {out[:300]!r}") from exc
        _require(isinstance(view, dict), f"{result.args[-1]}: expected one JSON object")
        return view

    @classmethod
    def conflicts(cls, result):
        entries = cls.object(result).get("conflicts")
        _require(isinstance(entries, list), "sync: expected conflicts array (empty on replay)")
        for event in entries:
            _require(isinstance(event, dict) and _relative(event.get("path")), "sync: invalid conflict path")
            copy = event.get("copy")
            _require(copy in (None, "") or (_relative(copy) and copy != event["path"]),
                     "sync: invalid conflict copy path")
        return entries

    def sync(self):
        return self.conflicts(self.raw("sync"))

    def no_conflicts(self, where):
        _require(self.sync() == [], f"{where}: sync reported unexpected or repeated conflicts")

    @classmethod
    def status_is(cls, result, clean: bool, where: str):
        _require(cls.object(result).get("clean") is clean, f"{where}: status should report clean={str(clean).lower()}")

    def views(self, clean: bool, where: str):
        self.status_is(self.raw("status"), clean, where)
        verify = self.raw("verify")
        if clean:
            self.ok(verify)
        else:
            self.rejected(verify, f"{where}: verify of dirty trees")

    @staticmethod
    def _check_tree(root, expected, where):
        actual = _tree(root)
        diff = sorted(name for name in actual.keys() | expected.keys() if actual.get(name) != expected.get(name))
        _require(not diff, f"{where}: {root.name} differs at {diff[:8]}")

    def both(self, expected, where):
        for root in (self.left, self.right):
            self._check_tree(root, expected, where)

    def put(self, name, data):
        for root in (self.left, self.right):
            _write(root, name, data)

    def conserved(self, common, name, first, second, where):
        """Return the one new copy, without prescribing its name or winner."""
        actual = _tree(self.left)
        candidates = actual.keys() - common.keys() - {name}
        problem = f"{where}: lost or duplicated a conflict version"
        _require(len(candidates) == 1, problem)
        copy, = candidates
        _require({actual.get(name), actual[copy]} == {first, second}, problem)
        expected = common | {name: actual[name], copy: actual[copy]}
        self.both(expected, where)
        return copy, expected

    def reported(self, events, name, copy):
        _require(len(events) == 1 and events[0]["path"] == name and events[0].get("copy") == copy,
                 f"sync did not report exactly the new conflict for {name!r}")


class _Child:
    def __init__(self, proc):
        self.proc = proc
        self.output = {"stdout": bytearray(), "stderr": bytearray()}
        self.open = set(self.output)
        self.reaped = False

    def markers(self):
        return [line for line in self.output["stderr"].splitlines(keepends=True) if line in (_WRITE, _PUBLISH)]


class _LiveCommands:
    """Read both child pipes without blocking on an incomplete line or full pipe."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.selector = selectors.DefaultSelector()
        self.children = []

    def start(self, argv):
        proc = self.ctx.spawn(argv)
        child = _Child(proc)
        self.children.append(child)
        proc.stdin.close()
        for channel in child.output:
            stream = getattr(proc, channel)
            os.set_blocking(stream.fileno(), False)
            self.selector.register(stream, selectors.EVENT_READ, (child, channel))
        return child

    def pump(self, timeout):
        for key, _ in self.selector.select(timeout):
            child, channel = key.data
            try:
                data = os.read(key.fd, 65536)
            except BlockingIOError:
                continue
            if data:
                child.output[channel].extend(data)
                _require(len(child.output[channel]) <= 2**21, f"{child.proc.args[-1]}: excessive {channel}")
            else:
                self.selector.unregister(key.fileobj)
                child.open.remove(channel)

    def _wait(self, condition, deadline, message):
        while not condition():
            rem = min(self.ctx.remaining(), deadline - time.monotonic())
            _require(rem > 0, message)
            self.pump(min(rem, 0.05))

    def finish(self, child):
        command = child.proc.args[-1]
        self._wait(lambda: child.proc.poll() is not None and not child.open, time.monotonic() + 10,
                   f"{command}: timed out waiting for process exit and pipe EOF")
        return subprocess.CompletedProcess(child.proc.args, child.proc.returncode,
                                           *(child.output[c].decode("utf-8", "replace") for c in ("stdout", "stderr")))

    def marker(self, child, expected, where, guard=None):
        def observed():
            if guard is not None:
                guard()
            return expected in child.markers() or "stderr" not in child.open

        self._wait(observed, time.monotonic() + 8,
                   f"{where}: timed out waiting for {expected.decode().strip()!r}")
        required = [_WRITE] if expected == _WRITE else [_WRITE, _PUBLISH]
        _require(child.markers() == required and child.proc.poll() is None,
                 f"{where}: missing, late, or repeated debug marker; "
                 f"exit={child.proc.returncode}, stderr={bytes(child.output['stderr'][-500:])!r}")

    def interrupt(self, child, where):
        alive = self.ctx.sigkill(child.proc)
        child.reaped = True
        result = self.finish(child)
        _require(alive and result.returncode == -signal.SIGKILL,
                 f"{where}: could not interrupt a live sync (exit {result.returncode})")
        return result

    def close(self):
        try:
            for child in self.children:
                if not child.reaped:
                    self.ctx.sigkill(child.proc)  # Also unregister naturally exited children.
            end = time.monotonic() + 0.25
            while self.selector.get_map() and time.monotonic() < end:
                self.pump(max(0, end - time.monotonic()))
        except CandidateProgramError:
            pass  # An excessive-output failure was already detected by the main loop.
        finally:
            self.selector.close()
            for child in self.children:
                child.proc.stdout.close()
                child.proc.stderr.close()


class _DirMirrorSyncDaemon:
    name = "dir_mirror_sync_daemon"
    max_in_flight = 4
    crash_scenarios = ("overwrite_at_write", "overwrite_at_publish", "delete_at_publish", "conflict_at_publish")

    def functional(self, ctx: ProgramServiceContext) -> None:
        m = _Mirror(ctx, "functional")
        edit = "photos from trip/景色.bin"
        gone = "archive/obsolete.bin"
        right_only = "journal/空 file"
        pinned = "already on both"
        original = b"\x00\xfforiginal\n" * 42
        left_initial = {edit: original, gone: b"archive contents", pinned: b"base"}
        right_initial = {right_only: b"", pinned: b"base"}
        for root, initial in ((m.left, left_initial), (m.right, right_initial)):
            for name, payload in initial.items():
                _write(root, name, payload)
        for _ in range(2):
            m.call("init")
            m._check_tree(m.left, left_initial, "init must not populate a mirror")
            m._check_tree(m.right, right_initial, "init must not populate a mirror")
        m.views(False, "uncommitted preexisting data")
        m.no_conflicts("initial merge of preexisting data")
        expected = left_initial | right_initial
        m.both(expected, "initial merge")
        m.views(True, "initial reconciliation")
        ctx.checkpoint("baseline_init_and_initial_reconciliation")

        old_stat = (m.right / edit).stat()
        new_data = bytes(b ^ 0xFF for b in original)  # same length, different bytes
        _write(m.right, edit, new_data)
        os.utime(m.right / edit, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        (m.left / gone).unlink()
        (m.right / right_only).unlink()
        fresh = "notes with spaces/new binary"
        _write(m.left, fresh, b"new in left\x00")
        # An init that forgets the baseline would resurrect one-sided deletes.
        m.call("init")
        m.views(False, "post-init unilateral changes")
        m.no_conflicts("unilateral edits and deletions")
        del expected[gone], expected[right_only]
        expected.update({edit: new_data, fresh: b"new in left\x00"})
        m.both(expected, "one-sided deletions and same-size edit")
        m.views(True, "after unilateral changes")
        m.no_conflicts("repeat sync after deletion")
        m.both(expected, "deletions remain in force")
        _write(m.right, gone, left_initial[gone])
        m.no_conflicts("recreation of a previously deleted path")
        expected[gone] = left_initial[gone]
        m.both(expected, "intentional recreation must propagate")
        ctx.checkpoint("directional_changes_and_tombstone_recreation")

        m.put(pinned, b"independent but identical edits")
        m.views(False, "equal trees with an uncommitted change")
        m.no_conflicts("identical independent changes")
        expected[pinned] = b"independent but identical edits"
        m.both(expected, "metadata-only convergence")
        m.views(True, "metadata-only convergence")
        ctx.checkpoint("equal_trees_are_not_clean_before_commit")

        for turn in range(2):
            # The second conflict recurs with the first generated copy still
            # occupied by live user data. Do not guess the naming scheme.
            left, right = f"left revision {turn}\n".encode(), f"right revision {turn}\x00".encode()
            _write(m.left, edit, left)
            _write(m.right, edit, right)
            m.views(False, f"divergent revisions {turn}")
            events = m.sync()
            copy, expected = m.conserved(expected, edit, left, right, f"divergent revisions {turn}")
            m.reported(events, edit, copy)
            m.no_conflicts("already reported conflict")
            m.both(expected, "idempotent sync after a conflict")
            m.views(True, "conflict committed")
        ctx.checkpoint("conflict_versions_and_occupied_copy")

        (m.right / edit).unlink()
        _write(m.left, edit, b"edited, not deleted")
        events = m.sync()
        _require(len(events) == 1 and events[0]["path"] == edit and events[0].get("copy") in (None, ""),
                 "delete/edit: expected one conflict at the edited path, without a copy")
        expected[edit] = b"edited, not deleted"
        m.both(expected, "delete/edit should keep the edit without duplicates")
        m.no_conflicts("delete/edit replay")
        m.views(True, "delete/edit committed")
        ctx.checkpoint("delete_edit_preserves_edit")

        self._paths(m, expected)
        ctx.checkpoint("pair_binding_and_static_path_safety")

    @staticmethod
    def _paths(m, expected):
        another = m.base / "unbound"
        another.mkdir()
        for roots in ((m.right, m.left, m.meta), (m.left, another, m.meta)):
            for command in ("init", "sync"):
                m.rejected(m.raw(command, roots=roots), "reuse of metadata with the wrong ordered pair")
        _require(_tree(another) == {}, "rejected root binding changed an unrelated tree")
        safety_meta = m.base / "fresh metadata"
        safety_meta.mkdir()
        nested = m.left / "nested-root"
        nested.mkdir()
        for roots in ((m.left, m.left, safety_meta), (m.left, nested, safety_meta), (m.left, m.right, nested)):
            m.rejected(m.raw("init", roots=roots), "overlapping roots")
        nested.rmdir()

        outside = m.base / "outside sentinel"
        _write(outside, "keep", b"must not be touched")
        alias = m.base / "symlink root"
        alias.symlink_to(outside, target_is_directory=True)
        m.rejected(m.raw("init", roots=(alias, m.right, safety_meta)), "symlink root argument")
        alias.unlink()

        escape = m.right / "escape"
        escape.symlink_to(outside, target_is_directory=True)
        _write(m.left, "escape/keep", b"would overwrite sentinel")
        m.rejected(m.raw("sync"), "directory symlink under a root")
        _require(escape.is_symlink() and _tree(outside) == {"keep": b"must not be touched"},
                 "directory symlink escaped the mirror roots")
        escape.unlink()
        (m.left / "escape/keep").unlink()

        escape = m.left / "linked file"
        escape.symlink_to(outside / "keep")
        m.rejected(m.raw("sync"), "file symlink under a root")
        _require(escape.is_symlink() and not (m.right / "linked file").exists()
                 and _tree(outside) == {"keep": b"must not be touched"}, "file symlink was followed or published")
        escape.unlink()
        pipe = m.left / "named pipe"
        os.mkfifo(pipe)
        m.rejected(m.raw("sync"), "special file under a root")
        pipe.unlink()
        m.both(expected, "path validation changed valid user files")
        m.views(True, "after removing rejected paths")

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        m = _Mirror(ctx, "concurrent")
        m.call("init")
        name = "shared/conflicting changes"
        base = {name: b"original", "kept": b"anchor", "remove me": b"removed only on right"}
        for rel, data in base.items():
            m.put(rel, data)
        m.no_conflicts("concurrent setup")
        new_common = {"kept": b"anchor", "nested/from left": b"left addition", "nested/from right": b"right addition"}
        _write(m.left, "nested/from left", new_common["nested/from left"])
        _write(m.right, "nested/from right", new_common["nested/from right"])
        (m.right / "remove me").unlink()
        left, right = b"left divergence\xff", b"right divergence\x00"
        _write(m.left, name, left)
        _write(m.right, name, right)
        m.views(False, "dirty before parallel commands")

        peer_names = ("sync", "status", "verify")
        with closing(_LiveCommands(ctx)) as live:
            writer = live.start(m.args("sync", pause=_PAUSE_MS))
            live.marker(writer, _WRITE, "isolation writer")
            peers = [live.start(m.args(command)) for command in peer_names]

            def still_waiting():
                for command, peer in zip(peer_names, peers):
                    _require(peer.proc.poll() is None and not peer.output["stdout"],
                             f"publication isolation: {command} returned while writer was paused")

            # Start the peers while the writer is staging, then check again
            # after it has made a visible file mutation, using the pipe events
            # rather than timing process creation.
            live.marker(writer, _PUBLISH, "isolation writer", guard=still_waiting)
            seen_at = time.monotonic()
            observe_until = seen_at + 0.6
            while True:
                _require(writer.proc.poll() is None and time.monotonic() - seen_at < _PAUSE_MS / 1000,
                         "publication isolation: writer left the pause before peer observation")
                still_waiting()
                remaining = observe_until - time.monotonic()
                if remaining <= 0:
                    break
                live.pump(min(0.025, remaining, ctx.remaining()))
            ctx.details["isolation"] = {"at": [_WRITE.decode().strip(), _PUBLISH.decode().strip()],
                                        "blocked_commands": list(peer_names),
                                        "publish_observed_ms": round((time.monotonic() - seen_at) * 1000)}
            ctx.checkpoint("mixed_commands_wait_for_publication")
            events = m.conflicts(live.finish(writer))
            _require(writer.markers() == [_WRITE, _PUBLISH], "isolation writer: missing or repeated debug markers")
            sync, status, verify = (live.finish(child) for child in peers)
            for child in peers:
                _require(not child.markers(), f"{child.proc.args[-1]}: debug marker without a debug request")
            _require(m.conflicts(sync) == [], "waiting sync reported a duplicate conflict")
            m.status_is(status, True, "waiting status after publication")
            m.ok(verify)

        copy, expected = m.conserved(new_common, name, left, right, "concurrent sync convergence")
        m.reported(events, name, copy)
        m.no_conflicts("post-concurrency replay")
        m.both(expected, "post-concurrency replay")
        m.views(True, "after all concurrent commands")
        ctx.checkpoint("converged_without_duplicate_conflicts")

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        rng = random.Random(27485)
        name = "project assets/clip.bin"
        common = {"anchor": b"prior committed generation", "other/empty": b""}
        for scenario in self.crash_scenarios:
            m = _Mirror(ctx, scenario)
            m.call("init")
            before = rng.randbytes(2 * 1024**2 + 723)
            after = rng.randbytes(3 * 1024**2 + 107)
            deleted = scenario == "delete_at_publish"
            conflict = scenario == "conflict_at_publish"
            marker = _WRITE if scenario == "overwrite_at_write" else _PUBLISH
            second = rng.randbytes(2 * 1024**2 + 125) if conflict else before
            for path, data in (common | {name: before}).items():
                m.put(path, data)
            m.no_conflicts("crash setup")
            m.views(True, "prior committed generation")
            if deleted:
                (m.left / name).unlink()
            else:
                _write(m.left, name, after)
            if conflict:
                _write(m.right, name, second)
            old = (None if deleted else after, second)
            new = (None, None) if deleted else (after, after)

            def probe():
                current = tuple(_probe(root / name, scenario) for root in (m.left, m.right))
                for index, data in enumerate(current):
                    allowed = (after, second) if conflict else (old[index], new[index])
                    _require(data in allowed, f"{scenario}: partial or unexpected bytes in side {index + 1} "
                             f"({len(data) if data is not None else 'missing'}); expected a whole old/new file")
                return current

            with closing(_LiveCommands(ctx)) as live:
                writer = live.start(m.args("sync", pause=max(_PAUSE_MS, 4000)))
                live.marker(writer, marker, scenario)
                observed = probe()  # Before kill, while the process is alive at the hook.
                visible_mutation = "original path changed" if observed != old else None
                if marker == _PUBLISH and conflict and not visible_mutation:
                    # Publishing a conflict copy before replacing originals
                    # is just as valid as publishing an original first.
                    for root in (m.left, m.right):
                        if any(data in (after, second) for path, data in _tree(root).items()
                               if path not in common and path != name):
                            visible_mutation = "an additional path held one complete conflict version"
                            break
                if marker == _PUBLISH:
                    _require(visible_mutation, f"{scenario}: publish marker arrived without visible file publication")
                killed = live.interrupt(writer, scenario)
                stopped = probe()

            def labels(pair):
                return ["absent" if value is None else "left-edit" if value == after else
                        "right-edit" if conflict else "baseline" for value in pair]

            ctx.details.setdefault("interruptions", {})[scenario] = {
                "command": "sync", "pid": writer.proc.pid, "signal": "SIGKILL", "returncode": killed.returncode,
                "marker": marker.decode().strip(), "visible_mutation": visible_mutation,
                "observed_left_right": labels(observed),
                "after_kill_left_right": labels(stopped),
            }
            # No verifier repair or edits between kill and retry. A lost intent
            # after replacing a conflicting original can destroy its only copy;
            # a rescan after only copying a loser can also duplicate the copy.
            retry = m.sync()
            if conflict:
                copy, expected = m.conserved(common, name, after, second, scenario)
                if retry:  # Recovery may already have committed the interrupted conflict.
                    m.reported(retry, name, copy)
            else:
                _require(retry == [], f"{scenario}: recovery invented a conflict")
                expected = common if deleted else common | {name: after}
                m.both(expected, f"{scenario}: retry did not converge")
            m.views(True, f"{scenario}: recovered state")
            m.no_conflicts(f"{scenario}: retry replay")
            m.both(expected, f"{scenario}: replay changed committed files")
            ctx.checkpoint(scenario)


register_program_service(_DirMirrorSyncDaemon())
