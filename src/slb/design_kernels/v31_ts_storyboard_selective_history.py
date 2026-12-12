"""Check collaborative storyboard views without interpreting a replica's packets."""

from __future__ import annotations

import random
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession


@dataclass(frozen=True)
class _Action:
    author: int
    command: dict
    seen: frozenset[str]
    moved: frozenset[str]


class _Violation(AssertionError):
    def __init__(self, code: str, **detail: Any):
        super().__init__(code)
        self.code, self.detail = code, detail


def _subtree(parents: dict, roots: list[str]) -> frozenset[str]:
    reached = set(roots)
    while additions := {n for n, p in parents.items() if p in reached} - reached:
        reached.update(additions)
    return frozenset(reached)


def _legal_order(actions: dict[str, _Action], todo: frozenset[str], state: dict, goal: dict) -> bool:
    """Existential serializability over enabled drops, not a replica algorithm.

    Only the small concurrent drop frontier branches. Even a disabled gesture or
    an intervening drag leaves its transitive ordering constraints intact.
    """
    if not todo:
        return state == goal
    for key in sorted(todo):
        action = actions[key]
        if action.seen & todo:
            continue
        node, parent = action.command["drop"], action.command["into"]
        updated = state if parent in _subtree(state, [node]) else {**state, node: parent}
        if _legal_order(actions, todo - {key}, updated, goal):
            return True
    return False


class _Board:
    def __init__(self, sessions: list[ProcessSession], seed: int):
        self.rng = random.Random(seed)
        self.sessions = sessions
        self.users = [self._id() for _ in sessions]
        self.frames = [self._id() for _ in range(self.rng.randint(5, 9))]
        self.trace: list[dict] = [{"frames": self.frames, "artists": self.users}]
        self.actions: dict[str, _Action] = {}
        self.packets: dict[str, Any] = {}
        self.receipts: list[set[str]] = [set() for _ in sessions]
        self.empty = dict.fromkeys(self.frames)
        self.parents: list[dict] = [self.empty for _ in sessions]
        self.choices: dict[frozenset[str], dict] = {frozenset(): self.empty}

    def _id(self) -> str:
        return f"art-{self.rng.getrandbits(64):016x}"

    def open(self, peer: int) -> None:
        self.trace.append({"open": peer})
        self.receipts[peer].clear()
        self.parents[peer] = self.empty
        result = self.sessions[peer].call({"artist": self.users[peer], "frames": self.frames})
        if result.get("ok") is not True:
            raise InvalidCandidate("Failed to start Editor")

    def visible(self, peer: int) -> frozenset[str]:
        # seen is transitive since an action can depend only on complete records.
        received = self.receipts[peer]
        return frozenset(k for k in received if self.actions[k].seen <= received)

    def edit(self, peer: int, **command: Any) -> str:
        key = self._id()
        seen = self.visible(peer)
        moved = _subtree(self.parents[peer], command.get("drag", []))
        self.actions[key] = _Action(peer, command, seen, moved)
        self.trace.append({"artist": peer, "id": key, **command})
        result = self.sessions[peer].call({"input": {"local": command, "id": key}})
        if "packet" not in result:
            raise _Violation("missing_history_record")
        self.packets[key] = result["packet"]
        self._check(peer, key, result)
        return key

    def deliver(self, peer: int, *keys: str) -> None:
        for key in keys:
            self.trace.append({"to": peer, "record": key})
            message = {"id": key, "author": self.users[self.actions[key].author], "packet": self.packets[key]}
            self._check(peer, key, self.sessions[peer].call({"input": message}))

    def sync(self) -> None:
        for peer, received in enumerate(self.receipts):
            missing = sorted(self.actions.keys() - received)
            self.rng.shuffle(missing)
            self.deliver(peer, *missing)

    def _check(self, peer: int, key: str, result: dict) -> None:
        self.receipts[peer].add(key)
        visible = self.visible(peer)
        scene = result.get("scene")
        if not isinstance(scene, dict) or set(scene) != set(self.frames):
            raise _Violation("frame_lost_or_invented")
        # Author order is known from actual UI calls. Other people's history
        # choices have no effect, even if their packets are delivered last.
        active = set()
        for k, action in self.actions.items():
            if k not in visible:
                continue
            cmd = action.command
            if "history" not in cmd:
                active.add(k)
            elif self.actions[cmd["history"]].author == action.author:
                (active.add if cmd["enabled"] else active.discard)(cmd["history"])
        parents = {}
        for node, rendered in scene.items():
            if not isinstance(rendered, dict) or not {"parent", "x", "y"} <= rendered.keys():
                raise _Violation("incomplete_frame", frame=node)
            parents[node] = rendered["parent"]
            if parents[node] is not None and parents[node] not in self.frames:
                raise _Violation("unknown_parent", frame=node)
            for axis in ("x", "y"):
                expected = sum(self.actions[k].command["d" + axis]
                               for k in active if node in self.actions[k].moved)
                got = rendered[axis]
                if type(got) not in (int, float) or got != expected:
                    raise _Violation("wrong_drag_footprint", frame=node, axis=axis, expected=expected,
                                     actual=str(got)[:80])
        drops = frozenset(k for k in active if "drop" in self.actions[k].command)
        if drops in self.choices:
            if self.choices[drops] != parents:
                raise _Violation("same_history_diverged", expected=self.choices[drops], actual=parents)
        else:
            if not _legal_order(self.actions, drops, self.empty, parents):
                raise _Violation("impossible_layer_tree", actual=parents)
            self.choices[drops] = parents
        self.parents[peer] = parents


def _personal_palette(b: _Board) -> None:
    frame, group, other = b.frames[:3]
    first = b.edit(0, drop=frame, into=group)
    move = b.edit(0, drag=[group, frame], dx=7, dy=-3)
    b.sync()
    b.edit(1, history=move, enabled=False)
    b.edit(1, drop=frame, into=other)
    b.edit(1, drag=[other], dx=-1, dy=9)
    b.sync()
    for target in (first, move):
        b.edit(0, history=target, enabled=False)
    b.edit(0, drag=[other], dx=3, dy=4)
    for target in (first, move, move):
        b.edit(0, history=target, enabled=True)
    b.sync()


def _selective_history(b: _Board) -> None:
    outer, inner, old, new = b.frames[:4]
    b.edit(0, drop=inner, into=outer)
    membership = b.edit(0, drop=old, into=inner)
    drag = b.edit(0, drag=[outer], dx=15, dy=-7)
    b.sync()
    # The old member keeps its original shift even after undoing its membership.
    b.edit(0, history=membership, enabled=False)
    b.edit(1, drop=new, into=inner)
    b.edit(1, drag=[old], dx=-4, dy=8)
    b.sync()
    b.edit(0, history=drag, enabled=False)
    b.edit(0, drag=[new], dx=12, dy=12)
    b.edit(0, history=drag, enabled=True)
    b.sync()


def _mutual_nesting(b: _Board) -> None:
    a, c, d, child = b.frames[:4]
    b.edit(2, drop=child, into=a)
    b.sync()
    moves = [b.edit(i, drop=u, into=v) for i, (u, v) in enumerate(((a, c), (c, d), (d, a)))]
    for peer in range(3):
        b.edit(peer, drag=[b.frames[peer]], dx=peer + 1, dy=-2)
    b.sync()
    # Disable the skipped edge's competitor. The old choice may now be legal.
    for peer, key in enumerate(moves):
        b.edit(peer, history=key, enabled=False)
        b.sync()
        b.edit(peer, history=key, enabled=True)
        b.sync()


def _independent_progress(b: _Board) -> None:
    a, c, d, child, outside = b.frames[:5]
    early = b.edit(0, drop=child, into=a)
    later = b.edit(0, drop=a, into=c)
    drag = b.edit(0, drag=[c, child], dx=-30, dy=7)
    b.deliver(1, drag, later)
    independent = b.edit(1, drag=[outside], dx=11, dy=20)
    b.deliver(2, independent)
    b.edit(1, drop=d, into=c)
    b.deliver(1, early)
    b.sync()


def _reopen_backwards(b: _Board) -> None:
    x, y, z = b.frames[:3]
    old = b.edit(1, drop=x, into=y)
    shift = b.edit(1, drag=[y], dx=13, dy=-7)
    b.sync()
    b.edit(0, drop=x, into=z)
    b.edit(1, history=shift, enabled=False)
    b.edit(1, history=shift, enabled=True)
    b.edit(1, history=old, enabled=False)
    b.sync()
    b.open(1)
    b.deliver(1, *reversed(b.actions), shift, old)
    b.edit(1, history=shift, enabled=False)
    b.sync()


def _concurrent_choices(b: _Board) -> None:
    a, c, d, child = b.frames[:4]
    one = b.edit(0, drop=child, into=a)
    two = b.edit(1, drop=child, into=c)
    b.sync()
    # Freeze the *candidate's* lawful winner into a new drag footprint.
    b.edit(2, drag=[a], dx=-17, dy=3)
    b.edit(2, drop=child, into=d)
    b.sync()
    b.edit(0, history=one, enabled=False)
    b.edit(1, history=two, enabled=False)
    b.sync()
    b.edit(0, history=one, enabled=True)
    b.edit(1, history=two, enabled=True)
    b.sync()


def _interleave(b: _Board) -> None:
    r = b.rng
    # Bound only the number of distinct drops (<=7), not the number of orders.
    plan = ["drop"] * r.randint(4, 7) + ["drag"] * 6 + ["palette"] * 6
    r.shuffle(plan)
    for kind in plan:
        peer = r.randrange(3)
        if b.actions and r.random() < .7:
            b.deliver(peer, *r.choices(list(b.actions), k=r.randint(1, 3)))
        known = sorted(k for k in b.visible(peer) if "history" not in b.actions[k].command)
        if kind == "drop":
            node = r.choice(b.frames)
            invalid = _subtree(b.parents[peer], [node])
            b.edit(peer, drop=node, into=r.choice([None] + sorted(set(b.frames) - invalid)))
        elif kind == "palette" and known:
            own = [k for k in known if b.actions[k].author == peer]
            b.edit(peer, history=r.choice(own or known), enabled=r.choice([False, False, True]))
        else:
            b.edit(peer, drag=r.sample(b.frames, r.randint(1, 4)), dx=r.randint(-40, 40), dy=r.randint(-40, 40))
    b.sync()
    peer = r.randrange(3)
    b.open(peer)
    replay = list(b.actions) + r.choices(list(b.actions), k=5)
    r.shuffle(replay)
    b.deliver(peer, *replay)
    b.edit(peer, drag=[r.choice(b.frames)], dx=8, dy=-2)
    b.sync()


_Scenario = Callable[[_Board], None]


def _gate(stage: Path, cases: list[tuple[_Scenario, int]]) -> dict:
    with ExitStack() as stack:
        sessions = [stack.enter_context(ProcessSession(["node", "harness.ts"], cwd=stage)) for _ in range(3)]
        for count, (scenario, seed) in enumerate(cases, 1):
            board = _Board(sessions, seed)
            try:
                for peer in range(3):
                    board.open(peer)
                scenario(board)
            except (ProcessKernelError, _Violation) as exc:
                return {"passed": False, "checks_run": count, "failure": str(exc), "counterexample": {
                    "scenario": scenario.__name__.lstrip("_"), "case_seed": seed,
                    "trace": board.trace, "code": getattr(exc, "code", "candidate_error"),
                    **getattr(exc, "detail", {}),
                }}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("v31_ts_storyboard_selective_history")
class Storyboard:
    name = "v31_ts_storyboard_selective_history"

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        samples = random.Random(seed).sample(range(2**32), 24)
        return {
            "gate1_safety": _gate(stage, [(_personal_palette, 11), (_selective_history, 13), (_mutual_nesting, 12)]),
            "gate2_usability": _gate(stage, [(_independent_progress, 21), (_concurrent_choices, 22)]),
            "gate3_self_healing": _gate(stage, [(_reopen_backwards, 31)]),
            "gate4_fuzz_interleaving": _gate(stage, [(_interleave, n) for n in samples]),
        }
