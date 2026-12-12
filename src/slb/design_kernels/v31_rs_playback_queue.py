"""Observe physical decoder leases and sound; never ask for the player's internal queue."""

from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessSession
from slb.design_kernels.rs_lsm_mvcc_compaction import _compile


@dataclass
class Load:
    item: int
    ready: bool = False
    started: bool = False
    paused: bool = False


class Violation(AssertionError):
    def __init__(self, message: str, evidence: dict):
        super().__init__(message)
        self.evidence = evidence


class Listening:
    """The queue's intended *remaining* path and each external deck's lifecycle."""

    def __init__(self, rpc: ProcessSession, scenario: str, seed: int, capacity: int, patience: int):
        self.rpc, self.scenario, self.seed = rpc, scenario, seed
        self.capacity, self.patience = capacity, patience
        self.queue: list[int] = []
        self.catalog: dict[int, int] = {}
        self.songs = random.Random(seed).sample(range(1 << 48), 3)
        self.remaining: list[int] = []
        self.failed: set[int] = set()
        self.decks: dict[int, Load] = {}
        self.late_loads: list[int] = []
        self.callbacks: list[tuple[str, int]] = []
        self.trace: list[dict] = []
        self.paused = False
        self.now = self.since = 0
        self.rpc.call({"input": [0, capacity, patience, seed]})

    def require(self, ok: bool, code: str) -> None:
        if not ok:
            raise Violation(code, {
                "code": code, "scenario": self.scenario, "seed": self.seed,
                "capacity": self.capacity, "patience": self.patience,
                "step": len(self.trace), "trace": self.trace[-16:],
                "remaining": self.remaining, "failed": sorted(self.failed),
                "device": {str(d): vars(load) for d, load in self.decks.items()},
            })

    @property
    def target(self) -> int | None:
        return self.remaining[0] if self.remaining else None

    def deck(self, item: int) -> int:
        return next(d for d, load in self.decks.items() if load.item == item)

    def event(self, kind: str, *args: int) -> None:
        opcode = ("init", "edit", "jump", "pause", "stop", "tick", "ready", "failed", "ended").index(kind)
        wire = [opcode, *args]
        old = self.target
        if kind == "edit":
            # Find the first survivor in OLD order before consulting the new suffix.
            anchor = next((i for i in self.remaining if i in args), None)
            self.queue = list(args)
            self.remaining = [] if anchor is None else [i for i in args[args.index(anchor):] if i not in self.failed]
            for item in args:
                self.catalog.setdefault(item, self.songs[item % 3])
            wire = [opcode, *(v for item in args for v in (item, self.catalog[item]))]
        elif kind == "jump":
            self.failed.discard(args[0])
            self.remaining = [i for i in self.queue[self.queue.index(args[0]):] if i not in self.failed]
        elif kind == "pause":
            self.paused = bool(args[0])
        elif kind == "stop":
            self.remaining = []
            self.paused = False
        elif kind == "tick":
            self.now = args[0]
            if old is not None and self.now - self.since >= self.patience and not self.decks[self.deck(old)].ready:
                self.failed.add(self.remaining.pop(0))
        elif (load := self.decks.get(args[0])) is not None:
            if kind == "ready":
                load.ready = True
            elif kind == "failed":
                self.failed.add(load.item)
                self.remaining.remove(load.item)
            elif kind == "ended":
                assert load.started and old == load.item
                self.remaining.pop(0)
        if self.target != old or kind == "jump":
            self.since = self.now

        # Reordering must retain useful work, without prescribing speculation depth.
        retained = set()
        spent = set()
        for deck, load in self.decks.items():
            if load.started and (old != self.target or kind == "jump"):
                spent.add(deck)
            elif load.item in self.remaining[:2]:
                retained.add(deck)
        effects = self.rpc.call({"input": wire})["effects"]
        self.trace.append({"event": kind, "args": args, "effects": effects[:12]})
        for op, deck, *values in effects:
            if op == 0:
                item, song = values
                self.require(len(self.decks) < self.capacity, "decoder capacity exceeded")
                self.require(item in self.remaining and song == self.catalog[item], "prepared abandoned or wrong song")
                self.require(not any(x.item == item for x in self.decks.values()), "duplicate preparation")
                self.decks[deck] = Load(item)
                continue
            self.require(deck in self.decks, "operation on released or unknown deck")
            load = self.decks[deck]
            if op == 3:
                self.require(deck not in retained, "discarded a needed handoff or current position")
                del self.decks[deck]
                if not load.ready and not (kind == "failed" and args[0] == deck):
                    self.late_loads.append(deck)
            elif op == 1:
                self.require(not self.paused and load.item == self.target, "played out of order or during pause")
                self.require(load.ready and not load.started, "restarted or played unready deck")
                self.require(not any(x.started and not x.paused for x in self.decks.values()), "overlapping songs")
                load.started = True
            else:
                self.require(load.started, "pause on unstarted deck")
                load.paused = values[0]
                self.require(load.paused or (not self.paused and deck not in spent), "brief stale or paused playback")
        for deck, load in self.decks.items():
            self.require(deck not in spent and load.item in self.remaining, "spent or abandoned decoder not released")
        if self.remaining:
            available = {x.item: x for x in self.decks.values()}
            self.require(self.target in available, "selected song was not prepared")
            current = available[self.target]
            if current.ready and not self.paused:
                self.require(current.started, "missed ready handoff")
            if current.started:
                self.require(current.paused == self.paused, "device pause disagrees with listener")
                if len(self.remaining) > 1:
                    self.require(self.remaining[1] in available, "audible song has no successor preload")

    def deliver(self, kind: str, item: int) -> int:
        deck = self.deck(item)
        self.event(kind, deck)
        self.callbacks.append((kind, deck))
        return deck


def _reorder(t: Listening) -> None:
    t.event("edit", 1, 4, 2, 7, 0)
    t.event("jump", 1)
    first = t.deliver("ready", 1)
    obsolete = t.deck(4)
    t.event("edit", 4, 1, 7, 2, 0)
    t.event("ready", obsolete)
    t.deliver("ready", 7)  # Same song, different occurrence.
    t.event("edit", 4, 2, 0, 7)  # First surviving old successor is now last.
    t.event("ended", first)
    t.deliver("ended", 7)
    t.event("jump", 0)
    t.deliver("ready", 0)
    t.event("stop")


def _jump(t: Listening) -> None:
    t.event("edit", 11, 9, 0, 8)
    t.event("jump", 11)
    first = t.deliver("ready", 11)
    t.deliver("ready", 9)
    t.event("jump", 9)
    t.event("ended", first)
    t.event("ready", first)
    old = t.deck(9)
    t.event("jump", 9)
    t.event("ready", old)  # A duplicate from the very same song and occurrence.
    t.event("failed", old)
    t.deliver("ready", 9)
    t.event("stop")
    t.event("failed", old)
    t.event("jump", 0)
    t.deliver("ready", 0)
    t.event("edit")


def _handoff(t: Listening) -> None:
    t.event("edit", 5, 8, 11, 2)
    t.event("jump", 5)
    t.deliver("ready", 5)
    t.deliver("ready", 8)
    first = t.deliver("ended", 5)
    t.event("ended", first)
    t.deliver("ended", 8)
    t.deliver("ready", 11)
    t.deliver("ready", 2)
    t.deliver("ended", 11)
    t.deliver("ended", 2)
    t.event("edit", 19)
    t.event("jump", 19)
    t.deliver("ready", 19)


def _pause(t: Listening) -> None:
    t.event("edit", 6, 10, 17, 3)
    t.event("jump", 6)
    t.deliver("ready", 6)
    t.event("pause", 1)
    t.deliver("ready", 10)
    t.event("pause", 0)
    t.event("pause", 1)
    t.deliver("ended", 6)
    t.event("tick", 500)
    t.event("pause", 0)
    t.event("pause", 1)
    t.event("jump", 3)
    t.deliver("ready", 3)
    t.event("stop")
    t.event("jump", 17)
    t.deliver("ready", 17)


def _failure(t: Listening) -> None:
    t.event("edit", 0, 3, 6, 8)
    t.event("jump", 0)
    t.deliver("ready", 0)
    broken = t.deliver("failed", 3)
    t.deliver("ready", 6)
    t.deliver("failed", 0)
    t.event("edit", 6, 0, 3, 8)
    t.event("stop")
    t.event("jump", 6)
    t.deliver("ready", 6)
    t.event("jump", 3)
    t.event("failed", broken)
    t.deliver("ready", 3)
    t.deliver("ended", 3)


def _stall(t: Listening) -> None:
    t.event("edit", 9, 7, 2, 5)
    t.event("jump", 9)
    t.deliver("ready", 9)
    t.event("tick", 50)  # Speculation is not foreground waiting.
    t.deliver("ended", 9)
    silent = t.deck(7)
    t.event("tick", 50 + t.patience - 1)
    t.event("edit", 7, 5, 2)
    t.event("tick", 50 + t.patience)
    t.event("ready", silent)
    t.event("tick", 999)
    t.deliver("ready", 2)
    t.deliver("ended", 2)
    t.event("jump", 7)
    t.deliver("ready", 7)


def _scrub(t: Listening) -> None:
    rng = random.Random(t.seed)
    ids = [0, 3, 6, 15, 1, 2, 11, 17, 2**64 - 1]
    t.catalog = {item: rng.choice(t.songs) for item in ids}
    t.event("edit", *ids)
    t.event("jump", 0)
    for _ in range(120):
        op = rng.randrange(100)
        if op < 17 or not t.queue:
            t.event("edit", *rng.sample(ids, rng.randrange(len(ids) + 1)))
        elif op < 31 or (not t.decks and op < 70):
            t.event("jump", rng.choice(t.queue))
        elif op < 42:
            t.event("pause", rng.randrange(2))
        elif op < 53:
            t.event("tick", t.now + rng.randrange(t.patience * 2))
        elif op < 58:
            t.event("stop")
        elif op < 70 and t.callbacks:
            t.event(*rng.choice(t.callbacks))
        elif op < 76 and t.late_loads:
            t.event("ready", rng.choice(t.late_loads))
        elif t.decks:
            load = rng.choice(list(t.decks.values()))
            if load.started:
                t.deliver(rng.choice(("ended", "ended", "failed")), load.item)
            elif not load.ready:
                t.deliver("failed" if rng.randrange(5) == 0 else "ready", load.item)
            else:
                t.deliver("ready", load.item)
    t.event("pause", 0)
    # Drain the surviving list and then send old traffic to an idle listener.
    while t.target is not None:
        target = t.target
        if not t.decks[t.deck(target)].ready:
            t.deliver("ready", target)
        t.deliver("ended", target)
    for notification in t.callbacks[-6:]:
        t.event(*notification)


def _gate(stage: Path, binary: Path, cases: Iterable[tuple]) -> dict:
    checks = 0
    for scenario, run, seed, capacity, patience in cases:
        checks += 1
        try:
            with ProcessSession([str(binary)], cwd=stage) as rpc:
                run(Listening(rpc, scenario, seed, capacity, patience))
        except Violation as exc:
            return {"passed": False, "checks_run": checks, "failure": str(exc), "counterexample": exc.evidence}
    return {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}


@register_design_kernel("v31_rs_playback_queue")
class PlaybackQueueSpec:
    name = "v31_rs_playback_queue"

    def evaluate_module(self, candidate_module, *, seed: int = 20261212) -> dict:
        raise InvalidCandidate("Playback queue requires a Rust workspace")

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        stage = stage.resolve()
        binary = _compile(stage)
        rng = random.Random(seed)
        return {
            "gate1_safety": _gate(stage, binary, [
                ("live-edit", _reorder, 61, 2, 7),
                ("jump-and-late-callbacks", _jump, 53, 3, 7),
            ]),
            "gate2_usability": _gate(stage, binary, [
                ("gapless-handoff", _handoff, 89, 2, 10),
                ("pause-and-buffer", _pause, 101, 3, 10),
            ]),
            "gate3_self_healing": _gate(stage, binary, [
                ("failed-occurrences", _failure, 43, 3, 4),
                ("silent-preload", _stall, 47, 2, 9),
            ]),
            "gate4_fuzz_interleaving": _gate(stage, binary, (
                ("scrub", _scrub, rng.getrandbits(64), rng.randint(2, 5), rng.randint(1, 15))
                for _ in range(24)
            )),
        }
