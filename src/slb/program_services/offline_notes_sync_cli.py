"""Black-box verifier for reconciling notes after disconnected edits.

Anchors: Syncthing #4305 (one edit silently wins), #2619 (identical conflict
copies), #8604 (Obsidian vault conflicts), and Obsidian Sync's documented
option to keep separate conflict files for manual review. Only CLI results
and ordinary filesystem activity are observed, not a storage format.
"""

from __future__ import annotations

import base64
import hashlib
import os
import random
import shutil
import signal
import stat
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext

from . import register_program_service

_KIB = 1024
_MIB = 1024 * _KIB


def _payload(rng: random.Random, size: int) -> str:
    # Real, poorly compressible text; large enough to have a disk write window.
    return base64.b64encode(rng.randbytes(size)).decode("ascii") + "\n"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Vault:
    def __init__(self, ctx: ProgramServiceContext, name: str):
        self.ctx = ctx
        self.root = ctx.workdir / name
        self.call("init")

    def args(self, command: str, *args) -> list[str]:
        return ["node", "cli.ts", "--vault", str(self.root), command, *map(str, args)]

    def raw(self, command: str, *args):
        return self.ctx.run_raw(self.args(command, *args), cwd=self.ctx.candidate_dir)

    def ok(self, result) -> str:
        if result.returncode != 0:
            command = " ".join(map(repr, result.args[4:7]))
            raise CandidateProgramError(
                f"{self.root.name}: {command} failed (exit {result.returncode}): {result.stderr[-1000:]}"
            )
        return result.stdout

    def call(self, command: str, *args) -> str:
        return self.ok(self.raw(command, *args))

    def write(self, note: str, text: str) -> None:
        self.call("write", "--note", note, "--content", text)

    def write_file(self, note: str, source: Path) -> None:
        self.call("write", "--note", note, "--file", source)

    def read(self, note: str) -> str:
        return self.call("read", "--note", note)

    def delete(self, note: str) -> None:
        self.call("delete", "--note", note)

    def sync(self, peer: _Vault) -> None:
        self.call("sync", "--peer", peer.root)

    def absent(self, note: str) -> None:
        result = self.raw("read", "--note", note)
        assert result.returncode > 0 and result.stderr.strip(), (
            f"{self.root.name}: missing {note!r} should give a nonzero exit with an explanation"
        )

    def paths(self) -> set[str]:
        # Split on the CLI delimiter only (also preserves leading/trailing spaces).
        output = self.call("list")
        paths = output.removesuffix("\n").split("\n") if output else []
        assert len(set(paths)) == len(paths), f"{self.root.name}: list repeated a note path"
        for name in paths:
            path = PurePosixPath(name)
            assert (
                name and name != "." and not path.is_absolute()
                and ".." not in path.parts and str(path) == name
            ), f"{self.root.name}: list returned an invalid path: {name!r}"
        return set(paths)

    def snapshot(self) -> dict[str, str]:
        return {name: self.read(name) for name in sorted(self.paths())}

    def expect(self, expected: dict[str, str], *, skip_contents: frozenset[str] = frozenset()) -> None:
        paths = self.paths()
        assert paths == expected.keys(), (
            f"{self.root.name}: note paths differ (missing {sorted(expected.keys() - paths)[:8]}, "
            f"unexpected {sorted(paths - expected.keys())[:8]})"
        )
        for path, text in expected.items():
            if path not in skip_contents:
                assert self.read(path) == text, f"{self.root.name}: wrong or damaged contents at {path!r}"


def _one_conflict(
    vault: _Vault, others: dict[str, str], note: str, drafts: set[str], *,
    skip_contents: frozenset[str] = frozenset(),
) -> dict[str, str]:
    paths = vault.paths()
    assert note in paths and others.keys() <= paths, f"{vault.root.name}: original or unrelated note disappeared"
    copies = paths - others.keys() - {note}
    assert len(copies) == 1, (
        f"{vault.root.name}: concurrent edits must keep exactly one conflict copy, found {len(copies)}"
    )
    copy, = copies
    main, alternate = vault.read(note), vault.read(copy)
    assert {main, alternate} == drafts, f"{vault.root.name}: a concurrent draft was lost or damaged"
    for path, text in others.items():
        if path not in skip_contents:
            assert vault.read(path) == text, f"{vault.root.name}: conflict changed unrelated note {path!r}"
    return {**others, note: main, copy: alternate}


def _file_stamps(root: Path):
    """Walk ordinary files without following symlinks amid concurrent publication."""
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    yield from _file_stamps(Path(entry.path))
                elif stat.S_ISREG(info.st_mode):
                    yield entry.path, (info.st_ino, info.st_size, info.st_mtime_ns)
    except FileNotFoundError:
        return


def _observe_write(vault: _Vault, baseline: dict) -> str | None:
    # Ignore tiny guard/coordination files. Look for material writes to the
    # chosen vault, without assuming filenames or the position of publication.
    threshold = 128 * _KIB
    growth = 0
    for path, stamp in _file_stamps(vault.root):
        before = baseline.get(path)
        size = stamp[1]
        if before is not None and before != stamp and before[1] - size >= threshold:
            return "existing data file shrank during command"
        if before != stamp:
            growth += max(0, size - (before[1] if before is not None else 0))
            if size >= threshold and before is not None and size == before[1]:
                return "existing data file modified during command"
            if growth >= threshold:
                return "new data written during command"
    return None


class _OfflineNotesSyncCLI:
    name = "offline_notes_sync_cli"
    max_in_flight = 6
    crash_scenarios = ("write_new_note", "overwrite_existing_note", "sync_local_receiver", "sync_peer_receiver")

    def functional(self, ctx: ProgramServiceContext) -> None:
        a, b, c = (_Vault(ctx, label) for label in ("laptop", "travel vault", "late peer"))
        note = "journal/Été notes.md"
        unaffected = "journal/Été notes.conflict.md"
        text = "# Out walking\n\nCafé · 雨\n  ending spaces  \n"
        source = ctx.workdir / "imported draft.md"
        source.write_text(text, encoding="utf-8")
        a.write_file(note, source)
        a.write(unaffected, "neighbor\n")
        b.write("empty.md", "")
        a.call("init")  # Reopening cannot reset the device or its notes.
        a.sync(b)
        common = {note: text, unaffected: "neighbor\n", "empty.md": ""}
        a.expect(common)
        b.expect(common)
        c.sync(b)
        b.write(note, "Back home\n\n")
        a.write("outbox/new.md", "from the other side")
        a.delete("empty.md")
        b.sync(a)
        shared = {note: "Back home\n\n", unaffected: "neighbor\n", "outbox/new.md": "from the other side"}
        a.expect(shared)
        b.expect(shared)
        a.absent("empty.md")
        c.sync(a)  # This device had not seen the deletion or the newer edit.
        c.expect(shared)
        c.absent("empty.md")
        ctx.checkpoint("updates_deletes_and_paths")

        left, right = "Laptop edit\n\nline two\n¿qué?\n", "Travel edit\nwith spaces  \n"
        a.write(note, left)
        b.write(note, right)
        others = {path: value for path, value in shared.items() if path != note}
        with tempfile.TemporaryDirectory(dir=ctx.workdir, prefix="fork-") as tmp:
            saved = Path(tmp)
            for vault in (a, b):
                shutil.copytree(vault.root, saved / vault.root.name)
            b.sync(a)
            first = _one_conflict(a, others, note, {left, right})
            b.expect(first)
            # Replay the same two offline histories with the caller reversed.
            for vault in (a, b):
                shutil.rmtree(vault.root)
                shutil.copytree(saved / vault.root.name, vault.root)
            a.sync(b)
            converged = _one_conflict(a, others, note, {left, right})
            assert converged[note] == first[note], "the original draft depends on who initiates sync"
            b.expect(converged)
        ctx.checkpoint("offline_edits_preserve_both")

        # Reconnect via the third device, which still has the pre-fork note.
        a.sync(c)
        c.sync(b)
        for i in range(4):
            (a.sync(b) if i % 2 == 0 else b.sync(a))
        for vault in (a, b, c):
            vault.expect(converged)
        ctx.checkpoint("replay_and_multi_peer")

        edited = "Edited while my laptop deleted this note\n"
        a.delete("outbox/new.md")
        b.write("outbox/new.md", edited)
        a.sync(b)
        found = a.snapshot()
        before = {path: text for path, text in converged.items() if path != "outbox/new.md"}
        assert found.keys() >= before.keys() and all(found[p] == t for p, t in before.items()), (
            "concurrent deletion changed unrelated notes"
        )
        assert [value for path, value in found.items() if path not in before] == [edited], (
            "concurrent delete must retain the complete concurrent edit without stale contents"
        )
        b.expect(found)
        b.sync(a)
        a.expect(found)
        # Listed conflict copies are distinct notes from a user's point of
        # view: editing or deleting the original must not discard them.
        a.write(note, "Chosen main text after review\n")
        a.sync(b)
        b.expect({**found, note: "Chosen main text after review\n"})
        b.delete(note)
        b.sync(a)
        del found[note]
        a.expect(found)
        b.expect(found)
        a.absent(note)
        ctx.checkpoint("concurrent_edit_and_delete")

    def _wave(self, ctx: ProgramServiceContext, actions):
        assert len(actions) == self.max_in_flight
        barrier = threading.Barrier(self.max_in_flight)

        def launch(entry):
            vault, *command = entry
            barrier.wait(timeout=ctx.remaining())
            return vault.ok(vault.raw(*command))

        with ThreadPoolExecutor(max_workers=self.max_in_flight) as pool:
            return list(pool.map(launch, actions))

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        a, b = (_Vault(ctx, label) for label in ("work", "home"))
        rng = random.Random(22838)
        anchor, fork = "existing/stable.md", "drafts/hand-off.md"
        stable = _payload(rng, _KIB)
        a.write(anchor, stable)
        a.write(fork, "common draft\n")
        a.sync(b)
        a.write(fork, "worked offline from home\n")
        b.write(fork, "worked offline from the road\n")
        expected = {anchor: stable}
        for wave in range(3):
            work = []
            for i in range(3):
                vault = (a if wave % 2 == 0 else b) if i < 2 else (b if wave % 2 == 0 else a)
                path = f"meetings/day-{wave}/part {i}.md"
                data = _payload(rng, _MIB)
                source = ctx.workdir / f"input-{wave}-{i}"
                source.write_text(data, encoding="utf-8")
                work.append((vault, "write", "--note", path, "--file", source))
                expected[path] = data
            *_, during = self._wave(ctx, [
                *work,
                (a, "sync", "--peer", b.root),
                (b, "sync", "--peer", a.root),
                (b if wave % 2 == 0 else a, "read", "--note", anchor),
            ])
            assert during == stable, "read during parallel write/sync returned damaged content"
            ctx.checkpoint(f"mixed_process_wave_{wave}")
        # The races need not publish in any particular order. Every successful
        # disjoint edit must survive and be available on both vaults after a sync.
        a.sync(b)
        assert expected.keys() <= a.paths() and expected.keys() <= b.paths(), "lost a successful concurrent write"
        drafts = {"worked offline from home\n", "worked offline from the road\n"}
        converged = _one_conflict(a, expected, fork, drafts)
        b.expect(converged)
        b.sync(a)
        a.expect(converged)
        b.expect(converged)
        ctx.checkpoint("no_lost_writes_and_convergence")

    @staticmethod
    def _interrupt(vault: _Vault, target: _Vault, scenario: str, *action) -> None:
        ctx = vault.ctx
        baseline = dict(_file_stamps(target.root))
        proc = ctx.spawn(vault.args(*action), cwd=ctx.candidate_dir)
        try:
            while proc.poll() is None:
                ctx.remaining()
                event = _observe_write(target, baseline)
                if event:
                    if ctx.sigkill(proc) and proc.returncode == -signal.SIGKILL:
                        ctx.details.setdefault("interruptions", {})[scenario] = {
                            "signal": "SIGKILL", "event": event, "target": target.root.name,
                        }
                        return
                    break
                time.sleep(0.0004)
            _, stderr = proc.communicate(timeout=ctx.remaining())
            if proc.returncode != 0:
                raise CandidateProgramError(f"{scenario}: {action[0]} ended before SIGKILL: {stderr[-1000:]}")
            raise RuntimeError(f"{scenario}: {action[0]} finished before a disk write could be interrupted")
        finally:
            if proc.poll() is None:
                ctx.sigkill(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        rng = random.Random(51906)
        large = _payload(rng, 22 * _MIB)
        source = ctx.workdir / "attachments converted to text.md"
        source.write_text(large, encoding="utf-8")
        committed = {f"collection/{n:02d}.md": _payload(rng, 3 * _KIB) for n in range(8)}
        for scenario in self.crash_scenarios:
            a = _Vault(ctx, f"{scenario}-local")
            for path, text in committed.items():
                a.write(path, text)
            if scenario in {"write_new_note", "overwrite_existing_note"}:
                self._recover_write(a, scenario, committed, source, large)
            else:
                self._recover_sync(a, scenario, committed, source, large)
            ctx.checkpoint(scenario)

    def _recover_write(self, a: _Vault, scenario: str, committed: dict[str, str], source: Path, large: str) -> None:
        note = "inbox/field report.md"
        old = "last saved draft\n\n"
        overwrite = scenario == "overwrite_existing_note"
        if overwrite:
            a.write(note, old)
        self._interrupt(a, a, scenario, "write", "--note", note, "--file", source)
        paths = a.paths()
        assert committed.keys() <= paths <= committed.keys() | {note}, "interrupted write lost or added unrelated paths"
        assert not overwrite or note in paths, "interrupted overwrite lost the last saved draft"
        for path, text in committed.items():
            assert a.read(path) == text, f"interrupted write damaged committed note {path!r}"
        if note in paths:
            permitted = (old, large) if overwrite else (large,)
            assert a.read(note) in permitted, "interrupted write exposed an incomplete note"
        a.write_file(note, source)
        a.expect({**committed, note: large})

    def _recover_sync(self, a: _Vault, scenario: str, committed: dict[str, str], source: Path, large: str) -> None:
        b = _Vault(a.ctx, f"{scenario}-peer")
        note, deleted, fork = "inbox/big note.md", "outdated.md", "field guide.md"
        a.write(deleted, "old contents that should not return\n")
        a.write(fork, "common field guide\n")
        a.sync(b)
        left, right = "local offline edits\n\n", "peer offline edits\n"
        a.write(fork, left)
        b.write(fork, right)
        a.delete(deleted)
        receiver, sender = (a, b) if scenario == "sync_local_receiver" else (b, a)
        sender.write_file(note, source)
        batch = {f"queue/page-{i}.md": f"pending upload {i}\n" for i in range(8)}
        for path, text in batch.items():
            sender.write(path, text)
        self._interrupt(a, receiver, scenario, "sync", "--peer", b.root)

        # A killed two-vault sync can have published to either, both, or neither.
        # Before retry, each vault still has its committed data and may expose
        # complete incoming notes, but must not expose partial or unrelated data.
        drafts = {left, right}
        bulk_digest = _digest(large)
        visible_drafts = set()
        for vault, own in ((a, left), (b, right)):
            paths = vault.paths()
            assert committed.keys() | {fork} <= paths, "interrupted sync lost committed note paths"
            if vault is sender:
                assert batch.keys() | {note} <= paths, "interrupted sync lost send-side commits"
            vault_drafts = []
            for path in sorted(paths):
                value = vault.read(path)
                if path in committed:
                    assert value == committed[path], f"interrupted sync damaged committed note {path!r}"
                elif path == note:
                    assert _digest(value) == bulk_digest, "interrupted sync returned a partial large note"
                elif path in batch:
                    assert value == batch[path], f"interrupted sync damaged queued note {path!r}"
                elif path == deleted:
                    assert vault is b and value == "old contents that should not return\n", (
                        "interrupted sync resurrected a deletion or damaged the old note"
                    )
                else:
                    assert value in drafts, f"interrupted sync exposed invalid draft data at {path!r}"
                    vault_drafts.append(value)
            assert own in vault_drafts and len(vault_drafts) == len(set(vault_drafts)), (
                "interrupted sync lost or duplicated a committed draft"
            )
            visible_drafts.update(vault_drafts)
        assert visible_drafts == drafts, "interrupted sync lost a draft"
        b.sync(a)
        bulk = frozenset({note})  # Check the large transfer once on each side after both replays.
        expected = _one_conflict(a, {**committed, **batch, note: large}, fork, drafts, skip_contents=bulk)
        b.expect(expected, skip_contents=bulk)
        a.sync(b)
        b.sync(a)
        a.expect(expected)
        b.expect(expected)
        a.absent(deleted)
        b.absent(deleted)


register_program_service(_OfflineNotesSyncCLI())
