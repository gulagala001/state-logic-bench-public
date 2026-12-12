"""Black-box checks for a local content-addressed backup tool.

The motivating storage model is the one used by backup tools such as restic:
forgetting a snapshot and collecting its unreachable data are separate actions.
The grader knows neither the candidate's on-disk format nor its chunk boundaries.
"""

from __future__ import annotations

import os
import random
import signal
import stat
import time
from pathlib import Path

from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext

from . import register_program_service
from ._common import _command_wave

_KIB = 1024
_MIB = 1024 * _KIB


def _write(root: Path, name: str, data: bytes) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _regular_files(root: Path):
    try:
        entries = os.scandir(root)
    except FileNotFoundError:
        return  # Another process may have just moved or dropped this directory.
    with entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                yield from _regular_files(entry.path)
            else:
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue  # A concurrent publication/collection moved this entry.
                if stat.S_ISREG(info.st_mode):
                    yield entry.path, info


def _bytes_on_disk(root: Path) -> int:
    # Count real file blocks rather than sparse lengths, and count hard links once.
    seen = set()
    total = 0
    for _, info in _regular_files(root):
        key = (info.st_dev, info.st_ino)
        if key not in seen:
            seen.add(key)
            total += info.st_blocks * 512
    return total


def _tree(root: Path) -> dict:
    if not root.is_dir() or root.is_symlink():
        raise CandidateProgramError(f"missing ordinary directory: {root}")
    entries = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if path.is_symlink():
            raise CandidateProgramError(f"unexpected symlink in restore: {rel}")
        if path.is_dir():
            entries[rel] = None
        elif path.is_file():
            entries[rel] = path.read_bytes()
        else:
            raise CandidateProgramError(f"unexpected filesystem entry in restore: {rel}")
    return entries


class _Repo:
    def __init__(self, ctx: ProgramServiceContext, name: str):
        self.ctx = ctx
        self.root = ctx.workdir / name
        self.bin = ctx.build_rust_binary()
        self.call("init")

    def args(self, command, *args) -> list[str]:
        return [str(self.bin), "--repo", str(self.root), command, *map(str, args)]

    def raw(self, command, *args):
        return self.ctx.run_raw(self.args(command, *args))

    @staticmethod
    def ok(result) -> None:
        if result.returncode != 0:
            raise CandidateProgramError(
                f"{result.args[3]} {result.args[4:5]} failed (exit {result.returncode}): {result.stderr[-1200:]}"
            )

    @staticmethod
    def rejected(result, reason: str) -> None:
        if result.returncode <= 0 or not result.stderr.strip():
            raise CandidateProgramError(f"{reason}: expected a nonzero exit with an error message")

    def call(self, command, *args) -> None:
        self.ok(self.raw(command, *args))

    def restore(self, ident: str, dest: Path, source: Path) -> None:
        self.call("restore", ident, dest)
        self.same_tree(dest, source)

    @staticmethod
    def same_tree(dest: Path, source: Path) -> None:
        expected, actual = _tree(source), _tree(dest)
        if expected != actual:
            changed = sorted(str(p) for p in expected.keys() | actual.keys()
                             if p not in expected or p not in actual or expected[p] != actual[p])
            raise CandidateProgramError(f"restore differs at {changed[:5]}")

    def space(self) -> int:
        return _bytes_on_disk(self.root)


class _ContentSnapshotCLI:
    name = "content_snapshot_cli"
    max_in_flight = 6
    crash_scenarios = ("snapshot_stream", "snapshot_many_files", "snapshot_publication", "prune_sweep")

    def functional(self, ctx: ProgramServiceContext) -> None:
        repo = _Repo(ctx, "repo")
        w = ctx.workdir
        rng = random.Random(58331)
        shared = rng.randbytes(4 * _MIB)
        edit = bytearray(shared)
        edit[_MIB + 137:_MIB + 457] = rng.randbytes(320)
        a, b, c = (w / label for label in ("source a", "source b", "source c"))
        _write(a, "assets/raw.bin", shared)
        _write(a, "obsolete.bin", rng.randbytes(3 * _MIB))
        (a / "assets/empty dir").mkdir()
        _write(b, "elsewhere/renamed.bin", shared)
        _write(b, "notes with spaces/empty", b"")
        _write(b, "readme", b"\x00\xff\nsecond version\n")
        _write(c, "assets/raw.bin", edit)
        _write(c, "readme", b"third version\n")
        repo.call("snapshot", "first", a)
        first = repo.space()
        repo.call("snapshot", "second", b)
        second = repo.space()
        assert second - first < _MIB, "snapshot duplicated identical file data"
        repo.call("snapshot", "third", c)
        assert repo.space() - second < 2 * _MIB, "small edit duplicated most of the file"
        ctx.checkpoint("subfile_sharing")

        before_replay = repo.space()
        replay_source = w / "replay-from-a-new-path"
        # A replay is about relative paths and bytes, not the source's pathname.
        _write(replay_source, "readme", b"\x00\xff\nsecond version\n")
        _write(replay_source, "notes with spaces/empty", b"")
        _write(replay_source, "elsewhere/renamed.bin", shared)
        repo.call("snapshot", "second", replay_source)
        assert repo.space() - before_replay < 64 * _KIB, "idempotent replay grew the repository"
        repo.rejected(repo.raw("snapshot", "second", c), "same ID with different contents")
        originals = {ident: source.rename(w / f"offline-{ident}")
                     for ident, source in (("first", a), ("second", b), ("third", c))}
        for ident, source in originals.items():
            repo.restore(ident, w / f"restore-{ident}", source)
        ctx.checkpoint("replay_conflict_and_restore")

        repo.call("forget", "first")
        repo.rejected(repo.raw("restore", "first", w / "forgotten"), "restore after forget")
        before_prune = repo.space()
        repo.call("prune")
        assert before_prune - repo.space() >= 2 * _MIB, "prune did not reclaim the forgotten payload"
        repo.call("verify")
        repo.restore("second", w / "second-after-prune", originals["second"])
        repo.restore("third", w / "third-after-prune", originals["third"])
        repo.call("prune")
        repo.call("verify")
        ctx.checkpoint("prune_preserves_live_chunks")

    def _wave(self, repo: _Repo, actions):
        assert len(actions) == self.max_in_flight
        return _command_wave(
            repo, actions, workers=self.max_in_flight, width=self.max_in_flight, cancel_pending_on_error=False,
        )

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        repo = _Repo(ctx, "repo")
        w = ctx.workdir
        rng = random.Random(91315)
        anchor = w / "anchor"
        shared, orphan = rng.randbytes(2 * _MIB), rng.randbytes(4 * _MIB)
        _write(anchor, "nested/anchor", shared)
        # Existing metadata makes read-modify-write races plausible without requiring
        # any candidate-specific scheduler hooks or altering candidate source.
        metadata = anchor / "project"
        metadata.mkdir()
        for n in range(1400):
            (metadata / f"record-{n:04d}-from-the-original-project.txt").touch()
        repo.call("snapshot", "anchor", anchor)

        expected = {"anchor": anchor}
        for round_no in range(2):
            retired = w / f"retired-{round_no}"
            reused = orphan if round_no == 0 else rng.randbytes(4 * _MIB)
            _write(retired, "reusable.bin", reused)
            repo.call("snapshot", "retired", retired)
            repo.call("forget", "retired")
            actions = []
            for n in range(3):
                ident = f"capture-{round_no}-{n}"
                source = w / ident
                _write(source, "common/anchor", shared)
                _write(source, "reuse-from-forgotten-snapshot", reused)
                _write(source, "new-data", rng.randbytes(3 * _MIB))
                expected[ident] = source
                actions.append(("snapshot", ident, source))
            dest = w / f"anchor-during-{round_no}"
            results = self._wave(repo, [*actions, ("restore", "anchor", dest), ("prune",), ("prune",)])
            for result in results:
                repo.ok(result)
            repo.same_tree(dest, anchor)
            repo.call("verify")
            for ident, source in expected.items():
                repo.restore(ident, w / f"after-{round_no}-{ident}", source)
            ctx.checkpoint(f"mixed_process_wave_{round_no}")

        left, right, another = (w / f"contender-{n}" for n in range(3))
        for source in (left, right, another):
            _write(source, "data", rng.randbytes(2 * _MIB))
            _write(source, "shared", shared)
        dest = w / "anchor-during-id-race"
        first, second, *rest = self._wave(repo, [
            ("snapshot", "contended", left), ("snapshot", "contended", right),
            ("snapshot", "disjoint", another), ("restore", "anchor", dest), ("prune",), ("verify",),
        ])
        assert (first.returncode == 0) != (second.returncode == 0), "conflicting concurrent snapshots must have one winner"
        winner, loser = (left, second) if first.returncode == 0 else (right, first)
        repo.rejected(loser, "concurrent same-ID conflict")
        for result in rest:
            repo.ok(result)
        repo.same_tree(dest, anchor)
        # A conflict or a concurrent collection may leave staging data, never a
        # lost commit. A final collection must preserve every winning snapshot.
        repo.call("prune")
        repo.call("verify")
        for ident, source in {**expected, "contended": winner, "disjoint": another}.items():
            repo.restore(ident, w / f"final-{ident}", source)
        ctx.checkpoint("one_winner_and_no_lost_commits")

    @staticmethod
    def _interrupt(repo: _Repo, scenario: str, action, observe) -> None:
        ctx = repo.ctx
        proc = ctx.spawn(repo.args(*action))
        try:
            while proc.poll() is None:
                ctx.remaining()
                observation = observe()
                if observation is not None:
                    if ctx.sigkill(proc) and proc.returncode == -signal.SIGKILL:
                        ctx.details.setdefault("interruptions", {})[scenario] = observation
                        return
                    break
                time.sleep(0.0005)
            _, stderr = proc.communicate()
            if proc.returncode != 0:
                raise CandidateProgramError(f"{scenario}: {action[0]} stopped before injection ({proc.returncode}): {stderr[-1200:]}")
            # A natural write window was not observed: this isn't evidence of a
            # storage bug, and must never count as a completed crash check.
            raise RuntimeError(f"{scenario}: {action[0]} finished before an observable disk mutation could be interrupted")
        finally:
            if proc.poll() is None:
                ctx.sigkill(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        w = ctx.workdir
        rng = random.Random(48593)
        anchor = w / "anchor"
        shared = rng.randbytes(_MIB)
        _write(anchor, "nested/anchor", shared)

        for scenario in self.crash_scenarios:
            repo = _Repo(ctx, scenario)
            repo.call("snapshot", "anchor", anchor)
            baseline = repo.space()
            source = w / f"input-{scenario}"
            if scenario == "prune_sweep":
                _write(source, "shared-with-anchor", shared)
                source.joinpath("old").mkdir()
                for n in range(1700):
                    _write(source, f"old/part-{n:05d}", rng.randbytes(7 * _KIB))
                repo.call("snapshot", "retired", source)
                repo.call("forget", "retired")
                before = repo.space()
                tracked = sorted((p, (info.st_ino, info.st_size)) for p, info in _regular_files(repo.root)
                                 if info.st_size >= 1024)
                # Spread the probe across the store rather than depending on
                # directory enumeration order or on a specific filename.
                tracked = tracked[::max(1, len(tracked) // 128)]

                def observe():
                    for path, old in tracked:
                        try:
                            info = os.stat(path)
                        except FileNotFoundError:
                            return "repository file removed during prune"
                        if (info.st_ino, info.st_size) != old:
                            return "repository file changed during prune"
                    if repo.space() > before + 64 * _KIB:
                        return "replacement data written during prune"
                    return None

                self._interrupt(repo, scenario, ("prune",), observe)
                repo.call("verify")
                repo.restore("anchor", w / f"{scenario}-before-retry", anchor)
                repo.call("prune")
                assert repo.space() <= baseline + 128 * _KIB, "interrupted prune did not converge"
                repo.rejected(repo.raw("restore", "retired", w / "retired-after-crash"), "forgotten ID returned")
            else:
                if scenario == "snapshot_stream":
                    _write(source, "large.bin", rng.randbytes(32 * _MIB))
                    growth = 256 * _KIB
                elif scenario == "snapshot_many_files":
                    for n in range(64):
                        _write(source, f"part-{n // 8}/binary-{n:03d}", rng.randbytes(256 * _KIB))
                    growth = 4 * _MIB
                else:
                    source.mkdir()
                    # A large directory tree expands publication, without
                    # depending on when or how the candidate chunks file data.
                    for group in range(32):
                        folder = source / f"project-{group:02d}"
                        folder.mkdir()
                        for n in range(500):
                            (folder / f"{n:03d}-{'document-with-a-long-name-' * 6}").touch()
                    growth = 0

                initial = {p: (s.st_ino, s.st_size, s.st_mtime_ns) for p, s in _regular_files(repo.root)}

                def observe():
                    if growth:
                        delta = repo.space() - baseline
                        return f"repository allocation grew by {delta} bytes" if delta >= growth else None
                    for path, info in _regular_files(repo.root):
                        stamp = (info.st_ino, info.st_size, info.st_mtime_ns)
                        if (path in initial and stamp != initial[path]) or (path not in initial and info.st_size > 0):
                            return "snapshot metadata write observed"
                    return None

                self._interrupt(repo, scenario, ("snapshot", "interrupted", source), observe)
                repo.call("verify")
                repo.restore("anchor", w / f"{scenario}-before-retry", anchor)
                dest = w / f"{scenario}-maybe-committed"
                result = repo.raw("restore", "interrupted", dest)
                if result.returncode == 0:
                    repo.same_tree(dest, source)  # Publication may have won the race with SIGKILL.
                else:
                    repo.rejected(result, "unpublished snapshot")
                    assert not dest.exists(), "an interrupted capture became a partial snapshot"
                    repo.call("prune")
                    assert repo.space() <= baseline + 128 * _KIB, "prune retained unfinished capture data"
                repo.call("snapshot", "interrupted", source)
                repo.call("prune")
                repo.restore("interrupted", w / f"{scenario}-after-retry", source)
            repo.call("verify")
            repo.restore("anchor", w / f"{scenario}-final", anchor)
            ctx.checkpoint(scenario)


register_program_service(_ContentSnapshotCLI())
