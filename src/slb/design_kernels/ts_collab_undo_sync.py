"""Black-box editor and network simulation for the TypeScript undo/sync task."""

from __future__ import annotations

import random
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession

_CLIENTS = ("ada", "bo", "chen")
_SETTLE_SECONDS = 18
_FUZZ_CASES = 20

# Views compare as sets of originating edits, not as wire or UI order.
_View = dict[str, list[dict[str, str]]]


class _Violation(AssertionError):
    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.details = details


@dataclass(frozen=True)
class _Packet:
    number: int
    source: str
    destination: str
    data: Any


class _World:
    """The transport never reads a payload or shares a JS process between peers."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.trace: deque[dict] = deque(maxlen=45)
        self.online = set(_CLIENTS)
        self.sessions: dict[str, ProcessSession] = {}
        self.views: dict[str, _View] = {client: {} for client in _CLIENTS}
        self.pending: list[_Packet] = []
        self.delivered: deque[_Packet] = deque(maxlen=40)
        self.now = 0
        self.packet_count = 0

    def start(self, stack: ExitStack, stage: Path) -> None:
        for client in _CLIENTS:
            self.sessions[client] = stack.enter_context(
                ProcessSession(["node", "harness.ts"], cwd=stage)
            )
        for client in _CLIENTS:
            self.trace.append({"start": client})
            self._call(client, {"start": {"self": client, "peers": [p for p in _CLIENTS if p != client]}})
            self.expect(client, {}, "new notebook is not empty")

    @staticmethod
    def _view(value: Any) -> _View:
        if not isinstance(value, dict):
            raise InvalidCandidate("publish(view) expects an object keyed by block name")
        for drafts in value.values():
            if not isinstance(drafts, list) or any(
                not isinstance(draft, dict) or set(draft) != {"id", "text"}
                or not all(isinstance(field, str) for field in draft.values())
                for draft in drafts
            ):
                raise InvalidCandidate("each block must contain an array of {id, text} alternatives")
        return {block: sorted(drafts, key=lambda draft: (draft["id"], draft["text"]))
                for block, drafts in value.items()}

    def _call(self, client: str, request: dict) -> None:
        try:
            result = self.sessions[client].call(request)
        except ProcessKernelError as exc:
            raise _Violation(f"replica raised an error: {exc}", client=client) from exc
        if result.get("ok") is not True or not isinstance(result.get("outgoing"), list):
            raise InvalidCandidate("malformed harness response")
        if "view" in result:
            self.views[client] = self._view(result["view"])
        for output in result["outgoing"]:
            if (not isinstance(output, dict) or set(output) != {"to", "data"}
                    or output["to"] not in _CLIENTS or output["to"] == client):
                raise InvalidCandidate("send(to, data) expects a peer address and JSON data")
            if client in self.online and output["to"] in self.online:
                self.packet_count += 1
                self.pending.append(_Packet(self.packet_count, client, output["to"], output["data"]))

    def step(self, client: str, event: dict) -> None:
        if event["kind"] not in ("packet", "clock"):
            self.trace.append({"client": client, **event})
        self._call(client, {"event": event})

    def link(self, client: str, online: bool) -> None:
        if (client in self.online) == online:
            return
        if online:
            self.online.add(client)
        else:
            self.online.remove(client)
        self.step(client, {"kind": "link", "online": online})

    def _deliver(self, packet: _Packet) -> None:
        if {packet.source, packet.destination} <= self.online:
            self.trace.append({"packet": packet.number, "from": packet.source, "to": packet.destination})
            self.step(packet.destination, {"kind": "packet", "from": packet.source, "data": packet.data})
            self.delivered.append(packet)

    def _pump(self, *, lossy: bool = False) -> None:
        # Limit one delivery round per tick; traffic generated in response can
        # only enter a later round. Retain the tail so it is not silently lost.
        batch, self.pending = self.pending[:60], self.pending[60:]
        self.rng.shuffle(batch)
        for packet in batch:
            roll = self.rng.random()
            if lossy and roll < 0.30:
                self.trace.append({"lost": packet.number})
                continue
            self._deliver(packet)
            if lossy and roll > 0.70:
                self._deliver(packet)

    def advance(self, seconds: int, *, traffic: str = "normal") -> None:
        for _ in range(seconds):
            self.now += 1
            self.trace.append({"clock": self.now, "traffic": traffic})
            for client in _CLIENTS:
                self.step(client, {"kind": "clock", "now": self.now})
            if traffic == "drop":
                self.pending.clear()
            elif traffic != "hold":
                self._pump(lossy=traffic == "lossy")

    def replay(self, packets: tuple[_Packet, ...]) -> None:
        self.trace.append({"replay": [packet.number for packet in packets]})
        for packet in reversed(packets):
            self._deliver(packet)
            self._deliver(packet)

    def expect(self, client: str, expected: _View, reason: str) -> None:
        actual = self.views[client]
        if expected != actual:
            raise _Violation(reason, client=client, expected=expected, observed=actual)


@dataclass(frozen=True)
class _Draft:
    block: str
    text: str
    older: frozenset[str]


class _Notebook:
    """Oracle for known delivery barriers, not an implementation of any wire protocol.

    Between barriers each user acts on a branch from the last communicated view.
    The journal models the ideal effects in test order, never packet arrival order.
    An undo is scoped to its creator even when a replacement has hidden its text.
    """

    def __init__(self, world: _World) -> None:
        self.world = world
        self.sent: dict[str, tuple[str, dict]] = {}
        self.drafts: dict[str, _Draft] = {}
        self.effects: list[tuple[str, bool]] = []
        self.known: dict[str, set[int]] = {c: set() for c in _CLIENTS}
        self.applied: dict[str, list[str]] = {c: [] for c in _CLIENTS}
        self.reverted: dict[str, list[str]] = {c: [] for c in _CLIENTS}

    def view(self, client: str) -> _View:
        alive: set[str] = set()
        for index in sorted(self.known[client]):
            target, enabled = self.effects[index]
            if enabled:
                alive.add(target)
            else:
                alive.discard(target)
        shadowed = {older for draft in alive for older in self.drafts[draft].older}
        result: _View = {}
        for origin in sorted(alive - shadowed):
            draft = self.drafts[origin]
            result.setdefault(draft.block, []).append({"id": origin, "text": draft.text})
        return result

    def gesture(self, client: str, kind: str, *, block: str = "status", text: str = "") -> str:
        origin = f"gesture-{len(self.sent) + 1}"
        event = {"kind": kind, "id": origin}
        self.sent[origin] = (client, event)
        if kind == "edit":
            event.update(block=block, text=text)
            parents = [version["id"] for version in self.view(client).get(block, [])]
            suppressed = set(parents)
            for parent in parents:
                suppressed.update(self.drafts[parent].older)
            self.drafts[origin] = _Draft(block, text, frozenset(suppressed))
            self.applied[client].append(origin)
            self.reverted[client].clear()
            effect = (origin, True)
        else:
            doing = self.applied[client]
            undone = self.reverted[client]
            source, destination = (doing, undone) if kind == "undo" else (undone, doing)
            effect = None
            if source:
                target = source.pop()
                destination.append(target)
                effect = (target, kind == "redo")
        if effect is not None:
            self.known[client].add(len(self.effects))
            self.effects.append(effect)
        self.world.step(client, event)
        connection = "online" if client in self.world.online else "offline"
        self.world.expect(client, self.view(client), f"{connection} {kind} produced the wrong local view")
        return origin

    def edit(self, client: str, block: str, text: str) -> str:
        return self.gesture(client, "edit", block=block, text=text)

    def repeat(self, origin: str) -> None:
        client, event = self.sent[origin]
        self.world.step(client, event)
        self.world.expect(client, self.view(client), "duplicate gesture changed the document")

    def check(self, reason: str) -> None:
        for client in _CLIENTS:
            self.world.expect(client, self.view(client), reason)

    def settle(self, reason: str) -> None:
        shared = set().union(*(self.known[client] for client in self.world.online))
        for client in self.world.online:
            self.known[client] = shared.copy()
        self.world.advance(_SETTLE_SECONDS)
        self.check(reason)


def _concurrent_drafts(book: _Notebook) -> None:
    book.edit("ada", "status", "arrived")
    book.edit("bo", "status", "arrived")  # same text does not make these one edit
    book.edit("chen", "handover", "")  # empty text is still a block
    book.settle("concurrent drafts or independent blocks were lost")
    past = tuple(book.world.delivered)
    book.edit("chen", "status", "both crews arrived")
    book.settle("editing after sync did not replace the observed alternatives")
    book.world.replay(past)
    book.check("stale packets resurrected replaced drafts")


def _author_undo(book: _Notebook) -> None:
    book.edit("ada", "status", "plan A")
    book.edit("bo", "status", "plan B")
    book.settle("concurrent drafts were not preserved before undo")
    book.gesture("ada", "undo")
    book.settle("undo damaged or hid a colleague's concurrent draft")
    book.gesture("ada", "redo")
    book.settle("redo failed to restore the original draft alongside a colleague's")
    book.edit("chen", "status", "joint plan")
    book.settle("joint edit failed to replace the two drafts")
    book.gesture("bo", "undo")
    book.settle("undo of an already hidden edit damaged its replacement")
    book.gesture("chen", "undo")
    book.settle("undo of the replacement revealed the wrong drafts")


def _replacement_lineage(book: _Notebook) -> None:
    book.edit("ada", "checks", "inspection pending")
    book.settle("initial text did not sync")
    book.edit("bo", "checks", "inspection underway")
    book.settle("the first replacement did not sync")
    book.edit("chen", "checks", "inspection complete")
    book.settle("the second replacement did not sync")
    book.gesture("bo", "undo")
    book.settle("undo resurrected old text behind a still-effective replacement")
    book.gesture("chen", "undo")
    book.settle("undo did not reveal the surviving earlier text")


def _offline_history(book: _Notebook) -> None:
    world = book.world
    world.link("ada", False)
    empty_undo = book.gesture("ada", "undo")
    first = book.edit("ada", "status", "ETA 19:00 🚉")
    book.repeat(empty_undo)
    book.edit("ada", "status", "ETA 19:20")
    undo = book.gesture("ada", "undo")
    book.repeat(undo)
    book.repeat(first)
    redo = book.gesture("ada", "redo")
    book.repeat(redo)
    book.gesture("ada", "undo")
    book.gesture("ada", "undo")
    book.gesture("ada", "redo")
    book.edit("ada", "access", "Use gate 4")
    book.gesture("ada", "redo")
    book.edit("bo", "status", "Crew at entrance")
    book.settle("connected writers could not continue while another editor was offline")


def _remote_redo(book: _Notebook) -> None:
    book.edit("ada", "status", "bring tools")
    book.settle("first draft did not sync")
    book.gesture("ada", "undo")
    book.settle("undo did not sync")
    book.edit("bo", "status", "bring lights")
    book.settle("remote edit did not sync")
    book.gesture("ada", "redo")
    book.settle("remote editing discarded local redo or redo overwrote remote work")


def _lost_reconnect(book: _Notebook) -> None:
    world = book.world
    book.edit("ada", "status", "awaiting update")
    book.settle("initial status did not sync")
    old = tuple(world.delivered)
    world.link("ada", False)
    book.edit("ada", "status", "west crew arrived")
    book.edit("ada", "equipment", "spare radio")
    book.gesture("ada", "undo")
    book.gesture("ada", "redo")
    book.edit("bo", "status", "east crew arrived")
    book.settle("online peers stopped syncing during the partition")
    world.link("ada", True)
    world.advance(4, traffic="drop")  # the handshake and its first retry can disappear
    world.advance(3, traffic="lossy")
    book.settle("reconnect lost offline work or failed to converge without further gestures")
    world.replay(old)
    book.check("pre-partition traffic rolled back recovered work")
    book.gesture("ada", "undo")
    book.settle("undo stopped working after reconnect")


def _relay_without_author(book: _Notebook) -> None:
    world = book.world
    world.link("chen", False)
    book.edit("ada", "assignment", "open the landing zone")
    book.settle("the only reachable peer did not receive the assignment")
    world.link("ada", False)
    world.link("chen", True)
    book.edit("chen", "assignment", "notify the dispatcher")
    book.settle("an online peer could not relay work from a disconnected author")
    book.edit("bo", "assignment", "landing zone open, dispatcher notified")
    book.settle("a reconciled block could not be edited again")
    world.link("ada", True)
    book.settle("the returning author did not receive relayed edits")


def _interleave(book: _Notebook, rng: random.Random) -> None:
    world = book.world
    blocks = ["status", "equipment", "débrief 🗒", "__proto__"]
    texts = ["", "ready", "ready", "hold position", "awaiting sign-off", "配备检查"]
    for wave in range(3):
        isolated = rng.choice(_CLIENTS)
        world.link(isolated, False)
        old = tuple(world.delivered)
        # A true same-block race per wave, followed by divergent author histories.
        book.edit(isolated, "status", rng.choice(texts))
        book.edit(rng.choice(sorted(world.online)), "status", rng.choice(texts))
        for _ in range(rng.randint(5, 10)):
            client = rng.choice(_CLIENTS)
            choice = rng.randrange(8)
            if choice < 4:
                book.edit(client, rng.choice(blocks), rng.choice(texts))
            elif choice < 6:
                book.gesture(client, "undo" if choice == 4 else "redo")
            elif choice == 6:
                book.repeat(rng.choice(list(book.sent)))
            else:
                world.advance(1, traffic=rng.choice(("drop", "hold")))
        if rng.choice((True, False)):
            book.settle(f"wave {wave}: reachable peers failed to merge during a partition")
            book.edit(rng.choice(sorted(world.online)), rng.choice(blocks), rng.choice(texts))
            book.gesture(isolated, rng.choice(("undo", "redo")))
        world.link(isolated, True)
        world.advance(rng.randint(0, 3), traffic="drop")
        world.advance(rng.randint(1, 3), traffic="lossy")
        book.settle(f"wave {wave}: copies diverged or lost edits after reconnect")
        world.replay(tuple(rng.sample(old, min(len(old), rng.randint(2, 8)))))
        book.check(f"wave {wave}: delayed duplicate packet rolled back the view")


_Case = Callable[[_Notebook], None]


def _run_gate(stage: Path, cases: list[tuple[str, int, _Case]]) -> dict:
    result: dict[str, Any] = {"passed": True, "checks_run": 0, "failure": None, "counterexample": None}
    for name, seed, run_case in cases:
        world = _World(random.Random(seed))
        result["checks_run"] += 1
        try:
            with ExitStack() as stack:
                world.start(stack, stage)
                run_case(_Notebook(world))
        except _Violation as exc:
            if result["passed"]:
                result.update(
                    passed=False, failure=str(exc),
                    counterexample={"scenario": name, "case_seed": seed, "trace": list(world.trace), **exc.details},
                )
    return result


@register_design_kernel("ts_collab_undo_sync")
class TsCollabUndoSync:
    name = "ts_collab_undo_sync"

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        if not (stage / "harness.ts").is_file():
            raise FileNotFoundError("missing staged harness.ts")
        seeds = random.Random(seed).sample(range(1 << 32), _FUZZ_CASES)
        fuzz_cases: list[tuple[str, int, _Case]] = [
            ("randomized-partitions-and-history", case_seed,
             lambda book, s=case_seed: _interleave(book, random.Random(s)))
            for case_seed in seeds
        ]
        return {
            "gate1_safety": _run_gate(stage, [
                ("concurrent-drafts", 11, _concurrent_drafts),
                ("author-undo", 12, _author_undo),
                ("replacement-lineage", 13, _replacement_lineage),
            ]),
            "gate2_usability": _run_gate(stage, [
                ("offline-history", 21, _offline_history),
                ("remote-does-not-reset-redo", 22, _remote_redo),
            ]),
            "gate3_self_healing": _run_gate(stage, [
                ("lost-reconnect", 31, _lost_reconnect),
                ("relay-after-author-leaves", 32, _relay_without_author),
            ]),
            "gate4_fuzz_interleaving": _run_gate(stage, fuzz_cases),
        }
