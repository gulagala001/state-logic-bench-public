"""Black-box checks for restartable working-tree migrations.

Git's apply command is the real-world anchor: a patch that does not apply
cleanly should leave the whole tree untouched (https://git-scm.com/docs/git-apply).
Here the operator also needs repeatable releases, undo and process-death recovery.
The checks only use public commands and ordinary working-tree observations.
"""

from __future__ import annotations

import shutil
import signal
import time
from functools import lru_cache
from pathlib import Path

from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext

from . import register_program_service
from ._common import _command_wave


@lru_cache(maxsize=16)
def _checksum(data: bytes) -> str:
    value = 0xCBF29CE484222325
    for byte in data:
        value = ((value ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return f"{value:016x}"


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _manifest(folder: Path, changes) -> Path:
    lines = []
    for n, (target, old, new) in enumerate(changes):
        op = "create" if old is None else "delete" if new is None else "modify"
        payload = "-" if new is None else f"payload files/{n:04}.bin"
        if new is not None:
            _write(folder / payload, new)
        lines.append("\t".join((op, target, "-" if old is None else _checksum(old),
                                "-" if new is None else _checksum(new), payload)))
    path = folder / "manifest.tsv"
    _write(path, ("\n".join(lines) + "\n").encode())
    return path


def _tree(root: Path) -> dict[str, bytes | None]:
    assert root.is_dir() and not root.is_symlink(), "working root is not an ordinary directory"
    entries = {}
    for p in root.rglob("*"):
        rel = p.relative_to(root).as_posix()
        assert not p.is_symlink(), f"unexpected symlink in working tree: {rel}"
        if p.is_dir():
            entries[rel] = None
        else:
            assert p.is_file(), f"unexpected working-tree entry: {rel}"
            entries[rel] = p.read_bytes()
    return entries


def _after(tree, changes):
    result = tree.copy()
    for name, _, new in changes:
        if new is None:
            del result[name]
        else:
            result[name] = new
            for parent in Path(name).parents:
                if parent != Path("."):
                    result[parent.as_posix()] = None
    return result


class _Workspace:
    def __init__(self, ctx: ProgramServiceContext, label: str, initial):
        self.ctx = ctx
        self.bin = ctx.build_rust_binary()
        self.base = ctx.workdir / label
        self.root = self.base / "working tree"
        self.state = self.base / "tool state"
        self.root.mkdir(parents=True)
        for name, data in initial.items():
            if data is None:
                (self.root / name).mkdir(parents=True, exist_ok=True)
            else:
                _write(self.root / name, data)
        seeded = _tree(self.root)
        self.call("init")
        self.tree_is(seeded, "init modified the working tree")
        self.before = seeded

    def args(self, command, *args):
        return [str(self.bin), "--root", str(self.root), "--state", str(self.state), command, *map(str, args)]

    def raw(self, command, *args):
        return self.ctx.run_raw(self.args(command, *args))

    @staticmethod
    def ok(result):
        if result.returncode != 0:
            raise CandidateProgramError(
                f"{result.args[5:]} failed (exit {result.returncode}): {result.stderr[-1200:]}"
            )
        return result.stdout

    @staticmethod
    def rejected(result, reason):
        assert result.returncode > 0 and result.stderr.strip(), f"{reason}: expected a failed command and error message"

    def call(self, *action):
        return self.ok(self.raw(*action))

    def reinit_drifted(self, drifted, history):
        result = self.raw("init")
        if result.returncode != 0:
            self.rejected(result, "re-init on external drift")
        self.tree_is(drifted, "re-init changed drifted tree")
        assert self.history() == history, "re-init changed transaction history"
        self.rejected(self.raw("verify"), "verify must detect an external edit after re-init")
        self.tree_is(drifted, "verify modified drifted tree")

    def applied(self, ident, manifest):
        self.call("apply", "--tx", ident, "--manifest", manifest)

    def undo(self, ident):
        self.call("rollback", "--tx", ident)

    @staticmethod
    def parse_history(out):
        rows = []
        seen = set()
        for line in out.splitlines():
            fields = line.split("\t")
            assert len(fields) == 2 and fields[0] and fields[1] in {"committed", "rolled_back"}, (
                f"invalid or unresolved status row: {line!r}"
            )
            ident, state = fields
            assert ident not in seen, f"duplicate status record for {ident}"
            seen.add(ident)
            rows.append((ident, state))
        return rows

    def history(self):
        return self.parse_history(self.call("status"))

    def tree_is(self, expected, label):
        actual = _tree(self.root)
        if actual != expected:
            mismatches = sorted(p for p in actual.keys() | expected.keys()
                                if p not in actual or p not in expected or actual[p] != expected[p])
            raise CandidateProgramError(f"{label}: working tree differs at {mismatches[:6]}")


class _TransactionalFilePatcher:
    name = "transactional_file_patcher"
    max_in_flight = 6
    crash_scenarios = ("apply_large_files", "apply_many_files", "rollback_large_files", "rollback_many_files")

    def functional(self, ctx: ProgramServiceContext) -> None:
        original = {
            "cfg/settings": b"old configuration\n", "obsolete": b"remove me\x00",
            "keep": b"unrelated\xff", "empty folder": None,
        }
        ws = _Workspace(ctx, "release", original)
        before = ws.before
        changes = [
            ("new/empty", None, b""), ("obsolete", original["obsolete"], None),
            ("cfg/settings", original["cfg/settings"], b"new configuration\n"),
            ("new/assets/icon.bin", None, b"\x00\xff\x80\n"),
        ]
        manifest = _manifest(ws.base / "valid", changes)
        assert ws.history() == [], "fresh workspace has history"
        ws.call("verify")

        # Put all drift/failure checks after some legal operations in the manifest.
        # No failed request may leave even the new parent directories behind.
        path = ws.root / "cfg/settings"
        path.write_bytes(b"outside edit\n")
        drifted = before | {"cfg/settings": path.read_bytes()}
        ws.rejected(ws.raw("apply", "--tx", "release-v2", "--manifest", manifest), "external drift")
        ws.tree_is(drifted, "drift rejection left changes")
        ws.reinit_drifted(drifted, [])
        path.write_bytes(original["cfg/settings"])
        ws.call("verify")
        ws.call("init")
        ws.tree_is(before, "clean re-init changed working tree")
        assert ws.history() == [], "clean re-init changed transaction history"
        ws.call("verify")

        stale = _manifest(ws.base / "stale", [*changes[:2], ("cfg/settings", b"stale plan", b"new")])
        missing = _manifest(ws.base / "missing", changes)
        (missing.parent / "payload files/0003.bin").unlink()
        corrupt = _manifest(ws.base / "corrupt", changes)
        _write(corrupt.parent / "payload files/0003.bin", b"wrong bytes")
        impossible = _manifest(ws.base / "impossible", [*changes, ("keep/child", None, b"file is not a directory")])
        duplicate = _manifest(ws.base / "duplicate", [*changes, changes[0]])
        for reason, invalid in [("stale precondition", stale), ("missing payload", missing),
                                ("payload checksum", corrupt), ("blocked ancestor", impossible),
                                ("duplicate target", duplicate)]:
            ws.rejected(ws.raw("apply", "--tx", "release-v2", "--manifest", invalid), reason)
            ws.tree_is(before, f"{reason} left partial changes")
            assert ws.history() == [], f"{reason} recorded a failed request as a transaction"
            ws.call("verify")
        ctx.checkpoint("reject_without_partial_changes")

        ws.applied("release-v2", manifest)
        after = _after(before, changes)
        ws.tree_is(after, "create/modify/delete")
        ws.call("verify")
        assert ws.history() == [("release-v2", "committed")]
        # Replays must not depend on the original payloads still being around.
        shutil.rmtree(manifest.parent / "payload files")
        ws.applied("release-v2", manifest)
        ws.rejected(ws.raw("apply", "--tx", "release-v2", "--manifest", stale), "same ID with a different manifest")
        ws.tree_is(after, "replay/conflict changed tree")
        assert ws.history() == [("release-v2", "committed")], "replay added history"
        ctx.checkpoint("atomic_apply_and_replay")

        next_changes = [("cfg/settings", after["cfg/settings"], b"another release"),
                        ("new/second", None, b"depends on the previous release")]
        ws.applied("release-v3", _manifest(ws.base / "next", next_changes))
        newest = _after(after, next_changes)
        ws.rejected(ws.raw("rollback", "--tx", "release-v2"), "only latest applied release can be undone")
        ws.tree_is(newest, "undo of older release")
        ws.undo("release-v3")
        ws.tree_is(after, "undo of latest release")

        new_file = ws.root / "new/empty"
        new_file.write_bytes(b"manual edit")
        ws.rejected(ws.raw("rollback", "--tx", "release-v2"), "rollback must protect manual edits")
        drifted = after | {"new/empty": b"manual edit"}
        ws.tree_is(drifted, "drifted rollback left changes")
        ws.reinit_drifted(drifted, [("release-v2", "committed"), ("release-v3", "rolled_back")])
        new_file.write_bytes(b"")
        ws.call("verify")
        ws.call("init")
        ws.tree_is(after, "clean re-init with live commit changed working tree")
        assert ws.history() == [("release-v2", "committed"), ("release-v3", "rolled_back")], (
            "clean re-init with live commit changed transaction history"
        )
        ws.call("verify")
        unexpected = ws.root / "untracked"
        unexpected.mkdir()
        ws.rejected(ws.raw("verify"), "verify must detect unexpected directories")
        unexpected.rmdir()
        ws.undo("release-v2")
        ws.undo("release-v2")
        ws.applied("release-v2", manifest)
        ws.rejected(ws.raw("apply", "--tx", "release-v2", "--manifest", stale), "undone ID reused")
        ws.tree_is(before, "rollback and its replays")
        ws.call("verify")
        assert ws.history() == [("release-v2", "rolled_back"), ("release-v3", "rolled_back")]
        ctx.checkpoint("protected_idempotent_rollback")

        outside = ws.base / "outside"
        outside.mkdir()
        _write(outside / "hold", b"outside bytes")
        linked = ws.root / "linked"
        linked.symlink_to(outside, target_is_directory=True)
        escape = _manifest(ws.base / "linked", [("linked/hold", b"outside bytes", b"must not escape")])
        ws.rejected(ws.raw("apply", "--tx", "escape", "--manifest", escape), "linked target")
        assert linked.is_symlink() and (outside / "hold").read_bytes() == b"outside bytes"
        linked.unlink()
        unsafe = _manifest(ws.base / "unsafe", [("../outside/hold", b"outside bytes", b"must not escape")])
        ws.rejected(ws.raw("apply", "--tx", "escape", "--manifest", unsafe), "path traversal")
        assert (outside / "hold").read_bytes() == b"outside bytes"
        ws.tree_is(before, "unsafe manifest changed working tree")
        ws.call("verify")
        ctx.checkpoint("paths_stay_in_tree")

    def _wave(self, ws, actions):
        assert len(actions) == self.max_in_flight
        return _command_wave(
            ws, actions, workers=self.max_in_flight, width=self.max_in_flight, cancel_pending_on_error=False,
        )

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        data = b"starting contents\x00\xff" * 2048
        names = [f"shared/part-{n:03d}" for n in range(96)]
        ws = _Workspace(ctx, "parallel", dict.fromkeys(names, data) | {"anchor": b"untouched"})
        expected = ws.before
        history = []
        # Alternate traversal order: uncoordinated writers can each overwrite
        # different ends of the same release, not just duplicate a record.
        for turn in range(2):
            old = expected[names[0]]
            left, right, independent = f"left-{turn}", f"right-{turn}", f"side-{turn}"
            changes = {
                left: [(p, old, f"left release {turn}\n".encode() * 4096) for p in names],
                right: [(p, old, f"right release {turn}\n".encode() * 4096) for p in reversed(names)],
                independent: [(f"separate/{turn}/added", None, b"non-overlapping work")],
            }
            actions = {ident: ("apply", "--tx", ident, "--manifest", _manifest(ws.base / ident, batch))
                       for ident, batch in changes.items()}
            a, b, c, replay, status, verify = self._wave(ws, [
                actions[left], actions[right], actions[independent], actions[independent], ("status",), ("verify",),
            ])
            assert (a.returncode == 0) != (b.returncode == 0), "conflicting concurrent applies must have exactly one winner"
            winner, loser = (left, b) if a.returncode == 0 else (right, a)
            ws.rejected(loser, "concurrent stale precondition")
            for result in (c, replay, verify):
                ws.ok(result)
            expected = _after(_after(expected, changes[winner]), changes[independent])
            ws.tree_is(expected, "concurrent transaction tore the working tree")
            ws.call("verify")
            observed = ws.history()
            assert observed[:len(history)] == history and set(observed[len(history):]) == {
                (winner, "committed"), (independent, "committed"),
            }, "concurrent transaction history lost or duplicated a commit"
            during = ws.parse_history(ws.ok(status))
            assert observed[:len(during)] == during and len(during) >= len(history), "status observed a non-serial history"
            history = observed
            ctx.checkpoint(f"mixed_process_wave_{turn}")

        # All six callers request the same legitimately state-changing operation.
        # Refusing extra callers is not a valid strategy for preventing races.
        final = [("anchor", b"untouched", b"finished"), ("final/present", None, b"done")]
        request = ("apply", "--tx", "same-id", "--manifest", _manifest(ws.base / "same-id", final))
        for result in self._wave(ws, [request] * self.max_in_flight):
            ws.ok(result)
        ws.tree_is(_after(expected, final), "concurrent idempotent apply")
        assert ws.history() == [*history, ("same-id", "committed")], "same-ID replay wrote extra history"
        ws.call("verify")
        ws.undo("same-id")
        ws.tree_is(expected, "undo after concurrent replays")
        ws.call("verify")
        ctx.checkpoint("six_idempotent_callers")

    @staticmethod
    def _interrupt(ws, action, names, fraction):
        def mark(path):
            try:
                info = path.lstat()
            except FileNotFoundError:
                return None
            return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

        # Observe real work in root, not private state files, test hooks, or a
        # sleep from process creation. Spread probes over the whole input.
        probes = [ws.root / name for name in names[::max(1, len(names) // 96)]]
        initial = [mark(p) for p in probes]
        ctx = ws.ctx
        proc = ctx.spawn(ws.args(*action))
        try:
            while proc.poll() is None:
                ctx.remaining()
                changed = sum(mark(p) != original for p, original in zip(probes, initial, strict=True))
                if changed >= max(1, int(len(probes) * fraction)):
                    if ctx.sigkill(proc) and proc.returncode == -signal.SIGKILL:
                        return {"command": action[0], "signal": "SIGKILL",
                                "changed_paths_observed": changed, "probed_paths": len(probes)}
                    break
                time.sleep(0.0005)
            _, stderr = proc.communicate()
            if proc.returncode != 0:
                raise CandidateProgramError(f"{action[0]} failed before crash injection ({proc.returncode}): {stderr[-1200:]}")
            return None  # Successful but no crash window hit. Never grant a checkpoint for this.
        finally:
            # Also unregister an already-exited child from the harness.
            if proc.poll() is None or proc.returncode != -signal.SIGKILL:
                ctx.sigkill(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()

    def _crash_case(self, ctx, scenario, attempt):
        large = scenario.endswith("large_files")
        undo = scenario.startswith("rollback")
        size = (4 if attempt == 0 else 8) * 1024**2 if large else 8192
        count = (12 if attempt == 0 else 18) if large else (420 if attempt == 0 else 1000)
        old = (b"original\x00" * (size // 9 + 1))[:size]
        new = (b"replacement\xff" * (size // 12 + 1))[:size]
        changes = []
        initial = {"seed": b"initial seed", "untouched/zero": b"", "empty dir": None}
        for n in range(count):
            if n % 4 == 3:
                changes.append((f"fresh/nested/part-{n:04d}", None, b"added\x00"))
            else:
                name = f"existing/part-{n:04d}"
                initial[name] = old
                changes.append((name, old, None if n % 4 == 2 else new))
        ws = _Workspace(ctx, f"{scenario}-{attempt}", initial)
        anchor = [("seed", b"initial seed", b"prior successful transaction")]
        ws.applied("anchor", _manifest(ws.base / "prior", anchor))
        before = _after(ws.before, anchor)
        after = _after(before, changes)
        manifest = _manifest(ws.base / "inputs", changes)
        action = ("apply", "--tx", "release", "--manifest", manifest)
        rollback = ("rollback", "--tx", "release")
        if undo:
            ws.applied("release", manifest)
            ws.tree_is(after, "setup before interrupted rollback")
        evidence = self._interrupt(ws, rollback if undo else action, [name for name, _, _ in changes],
                                   fraction=0 if large else 0.28)
        if evidence is None:
            ws.tree_is(before if undo else after, f"{scenario} completed before injection")
            ws.call("verify")
            shutil.rmtree(ws.base)
            return False
        ctx.details.setdefault("interruptions", {})[scenario] = evidence

        # No repair by the verifier. The first restart must automatically recover.
        verification = ws.raw("verify")
        recovered = _tree(ws.root)
        assert recovered == before or recovered == after, f"{scenario}: restart left a torn working tree"
        ws.ok(verification)
        history = ws.history()
        assert history and history[0] == ("anchor", "committed"), "crash lost the prior transaction"
        if recovered == after:
            assert history[1:] == [("release", "committed")], "post-crash history misses the applied transaction"
        elif undo:
            assert history[1:] == [("release", "rolled_back")], "undo recovery did not record the outcome"
        else:
            assert history[1:] in ([], [("release", "rolled_back")]), "history claims a commit absent from root"

        if not undo:
            ws.call(*action)
            if history[1:] == [("release", "rolled_back")]:
                ws.tree_is(before, "replay resurrected a recovered rollback")
                ws.applied("retry", manifest)
                ws.tree_is(after, "fresh request after interrupted apply")
                ws.call("verify")
                ws.undo("retry")
                ws.undo("retry")
            else:
                ws.tree_is(after, "apply retry after crash")
                ws.call("verify")
                ws.call(*rollback)
                ws.call(*rollback)
        else:
            ws.call(*rollback)
            ws.call(*rollback)
        ws.tree_is(before, "crash retry did not converge to the prior release")
        ws.call("verify")
        assert all(state == "rolled_back" for _, state in ws.history()[1:])
        ws.undo("anchor")
        ws.tree_is(ws.before, "prior release can no longer be undone")
        ws.call("verify")
        ctx.checkpoint(scenario)
        shutil.rmtree(ws.base)
        return True

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        for scenario in self.crash_scenarios:
            for attempt in range(2):
                if self._crash_case(ctx, scenario, attempt):
                    break
            else:
                raise RuntimeError(f"{scenario}: no working-tree mutation could be interrupted with SIGKILL")


register_program_service(_TransactionalFilePatcher())
