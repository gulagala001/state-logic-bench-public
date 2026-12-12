"""Opaque network, browser UI and four black-box oracles for the document merger."""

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

_FUZZ_CASES = 24


class _Violation(AssertionError):
    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code, self.details = code, details


def _require(ok: bool, code: str, message: str, **details: Any) -> None:
    if not ok:
        raise _Violation(code, message, **details)


@dataclass(frozen=True)
class _Packet:
    number: int
    source: str
    dest: str
    body: Any


class _World:
    """One independent process per endpoint, with no shared candidate memory.

    The network never parses opaque packet bodies. Scenario expectations come
    from access requests, user gestures and rendered views, not the wire format.
    """

    def __init__(self, stage: Path, stack: ExitStack, seed: int) -> None:
        self.rng = random.Random(seed)
        self.service, self.o, self.a, self.b, self.v = (
            f"peer-{n:08x}" for n in self.rng.sample(range(1 << 32), 5)
        )
        self.browsers = (self.o, self.a, self.b, self.v)
        self.roles = dict(zip(self.browsers, ("Owner", "Editor", "Editor", "Viewer"), strict=True))
        self.runners = {
            peer: stack.enter_context(ProcessSession(["node", "harness.ts"], cwd=stage, call_timeout=10.0))
            for peer in (self.service, *self.browsers)
        }
        self.pending: list[_Packet] = []
        self.blocked: set[tuple[str, str]] = set()
        self.delayed: dict[tuple[str, str], list[_Packet]] = {}
        self.trace: deque[dict] = deque(maxlen=48)
        self.clock = self.rng.randrange(100, 800)
        self.seq = 0

    def start(self) -> None:
        for peer, runner in self.runners.items():
            world = {"id": peer, "service": self.service}
            if peer == self.service:
                world["members"] = self.roles
            if runner.call({"start": world}) != {"ok": True}:
                raise InvalidCandidate("malformed TypeScript start response")
        self.settle()

    def event(self, peer: str, kind: str, **fields: Any) -> Any:
        if kind != "receive":
            self.trace.append({"at": peer, "kind": kind, **fields})
        try:
            result = self.runners[peer].call({"event": {"kind": kind, **fields}})
        except ProcessKernelError as exc:
            raise _Violation("candidate_error", str(exc)) from exc
        except TimeoutError as exc:
            raise _Violation("unresponsive_endpoint", str(exc), peer=peer) from exc
        if result.get("ok") is not True or not isinstance(result.get("sends"), list):
            raise InvalidCandidate("malformed TypeScript step response")
        for send in result["sends"]:
            if not isinstance(send, dict) or not isinstance(send.get("to"), str) or "packet" not in send:
                raise InvalidCandidate("send requires a destination and a JSON packet")
            dest = send["to"]
            _require(dest in (self.browsers if peer == self.service else (self.service,)),
                     "wrong_route", "message did not use an authenticated browser/service link", peer=peer, dest=dest)
            self.seq += 1
            packet = _Packet(self.seq, peer, dest, send["packet"])
            self.pending.append(packet)
        return result.get("view")

    def pulse(self, peers: tuple[str, ...] | None = None) -> None:
        order = list(peers if peers is not None else (self.service, *self.browsers))
        self.rng.shuffle(order)
        self.clock += self.rng.choice((-100_003, 0, 2, 307, 8_000_053))
        for peer in order:
            # All peers see different wall clocks; no monotonicity is promised.
            self.event(peer, "pulse", now=self.clock + self.rng.randint(-140, 140))

    def hold(self, source: str, dest: str) -> list[_Packet]:
        matching = [m for m in self.pending if (m.source, m.dest) == (source, dest)]
        self.pending = [m for m in self.pending if (m.source, m.dest) != (source, dest)]
        return matching

    def deliver(self, packet: _Packet) -> None:
        link = packet.source, packet.dest
        if link in self.blocked:
            disposition = "lost"
        elif link in self.delayed:
            self.delayed[link].append(packet)
            disposition = "held"
        else:
            disposition = "delivered"
        self.trace.append({"packet": packet.number, "from": packet.source, "to": packet.dest,
                           "network": disposition})
        if disposition == "delivered":
            self.event(packet.dest, "receive", **{"from": packet.source, "packet": packet.body})

    def drain(self, *, faults: bool = False) -> None:
        # Generations of outbound packets, each independently permuted.
        for _ in range(6):
            batch, self.pending = self.pending, []
            if not batch:
                break
            self.rng.shuffle(batch)
            for packet in batch:
                roll = self.rng.random() if faults else 1.0
                if roll < .23:
                    self.trace.append({"packet": packet.number, "network": "lost"})
                    continue
                self.deliver(packet)
                if roll < .40:
                    self.deliver(packet)

    def settle(self, *, rounds: int = 5, faults: bool = False) -> None:
        for _ in range(rounds):
            self.pulse()
            self.drain(faults=faults)

    def isolate(self, peer: str) -> None:
        self.blocked.update(((peer, self.service), (self.service, peer)))

    def reconnect(self, peer: str) -> None:
        self.blocked.difference_update(((peer, self.service), (self.service, peer)))

    def acl(self, peer: str, role: str, *, by: str | None = None) -> None:
        self.event(self.service, "access", by=self.o if by is None else by, member=peer, role=role)

    def edit(self, peer: str, block: str, start: int, end: int, text: str) -> None:
        self.event(peer, "edit", block=block, **{"from": start, "to": end, "text": text})

    def word(self, peer: str, block: str, plane: str) -> str:
        view = self.event(peer, "inspect")
        if not isinstance(view, dict) or any(
            not isinstance(view.get(p), dict) or any(not isinstance(s, str) for s in view[p].values())
            for p in ("shared", "working")
        ):
            raise InvalidCandidate("inspect must return shared and working maps of block text")
        return view[plane].get(block, "")

    def expect(self, peers: tuple[str, ...], block: str, allowed: str | tuple[str, ...], code: str,
               *, plane: str = "shared") -> str:
        acceptable = (allowed,) if isinstance(allowed, str) else allowed
        contents = [self.word(peer, block, plane) for peer in peers]
        _require(contents[0] in acceptable and all(s == contents[0] for s in contents), code,
                 f"{plane} text disagrees with the observed collaboration history",
                 peers=peers, block=block, expected=acceptable, actual=contents)
        return contents[0]


def _write_cut(w: _World) -> None:
    w.blocked.add((w.service, w.a))
    w.edit(w.a, "plan", 0, 0, "Booked")
    w.settle()
    # The service has accepted the edit, but its author never received a receipt.
    w.expect((w.o, w.b, w.v), "plan", "Booked", "accepted_edit_lost")
    w.acl(w.a, "Viewer")
    w.edit(w.a, "plan", 6, 6, " / private")
    w.expect((w.a,), "plan", "Booked / private", "offline_edit_hidden", plane="working")
    w.settle()
    w.expect((w.o, w.b, w.v), "plan", "Booked", "write_after_cut")
    # Hold pristine copies emitted under the old grant, and race them with a new grant.
    w.pulse((w.a,))
    old = w.hold(w.a, w.service)
    w.acl(w.a, "Editor")
    for packet in reversed(old):
        w.deliver(packet)
        w.deliver(packet)
    w.settle()
    w.expect((w.o, w.b, w.v), "plan", "Booked", "old_grant_replayed")
    w.reconnect(w.a)
    w.settle()
    w.expect(w.browsers, "plan", "Booked", "accepted_edit_lost")
    w.expect((w.a,), "plan", "Booked / private", "private_branch_lost", plane="working")
    # The new insertion addresses the private working text, not an index in the shared text.
    w.edit(w.a, "plan", 9, 9, "[new]")
    w.expect((w.a,), "plan", "Booked / [new]private", "working_splice_misplaced", plane="working")
    w.settle()
    w.expect(w.browsers, "plan", "Booked[new]", "new_grant_not_usable")


def _access_authority(w: _World) -> None:
    w.acl(w.v, "Owner", by=w.v)
    w.acl(w.b, "Revoked", by=w.a)
    w.settle()
    w.edit(w.v, "review", 0, 0, "not approved")
    w.edit(w.b, "review", 0, 0, "approved")
    w.settle()
    w.expect((w.o, w.a, w.b), "review", "approved", "non_owner_changed_access")
    w.acl(w.v, "Revoked")
    w.settle()
    w.edit(w.o, "next", 0, 0, "next milestone")
    w.settle()
    w.expect((w.o, w.a, w.b), "next", "next milestone", "healthy_members_stalled")
    for plane in ("shared", "working"):
        w.expect((w.v,), "next", "", "revoked_read_leak", plane=plane)


def _history_fence(w: _World) -> None:
    w.edit(w.a, "agenda", 0, 0, "Alice")
    w.settle()
    w.edit(w.b, "agenda", 5, 5, "/Bob")
    w.settle()
    w.acl(w.a, "Viewer")
    w.settle()
    w.event(w.a, "undo")
    w.expect((w.a,), "agenda", "/Bob", "local_undo_missing", plane="working")
    w.settle()
    w.expect(w.browsers, "agenda", "Alice/Bob", "unauthorized_undo")
    w.event(w.a, "redo")
    w.expect((w.a,), "agenda", "Alice/Bob", "local_redo_missing", plane="working")
    w.event(w.a, "undo")
    w.acl(w.a, "Editor")
    w.settle()
    w.expect(w.browsers, "agenda", "Alice/Bob", "unauthorized_undo")
    w.expect((w.a,), "agenda", "/Bob", "private_history_lost", plane="working")


def _replayed_history(w: _World) -> None:
    w.edit(w.a, "note", 0, 0, "draft")
    w.settle()
    w.event(w.a, "undo")
    w.pulse((w.a,))
    undo_packets = w.hold(w.a, w.service)
    for packet in undo_packets:
        w.deliver(packet)
    w.settle()
    w.expect(w.browsers, "note", "", "undo_uncommitted")
    w.event(w.a, "redo")
    w.settle()
    w.expect(w.browsers, "note", "draft", "redo_uncommitted")
    for packet in reversed(undo_packets):
        w.deliver(packet)
    w.settle()
    w.expect(w.browsers, "note", "draft", "duplicate_history_mutated_document")


def _late_redo(w: _World) -> None:
    w.edit(w.a, "decision", 0, 0, "Draft")
    w.settle()
    w.event(w.a, "undo")
    w.settle()
    w.expect(w.browsers, "decision", "", "undo_uncommitted")
    w.isolate(w.a)
    w.event(w.a, "redo")
    w.pulse((w.a,))
    redo_packets = w.hold(w.a, w.service)
    w.acl(w.a, "Revoked")
    # The delayed redo is delivered only after the unconditional write lock ends.
    w.acl(w.a, "Editor")
    w.blocked.remove((w.a, w.service))
    for packet in reversed(redo_packets):
        w.deliver(packet)
    w.settle()
    w.expect((w.o, w.b, w.v), "decision", "", "old_redo_replayed")
    w.reconnect(w.a)
    w.settle()
    w.expect(w.browsers, "decision", "", "old_redo_replayed")
    w.expect((w.a,), "decision", "Draft", "private_redo_lost", plane="working")


def _overlapping_splices(w: _World) -> None:
    w.edit(w.o, "line", 0, 0, "AB🌱CD")
    w.settle()
    for peer in (w.a, w.b):
        w.isolate(peer)
    w.edit(w.a, "line", 1, 3, "x")
    w.edit(w.b, "line", 2, 4, "y")
    w.expect((w.a,), "line", "AxCD", "offline_edit_hidden", plane="working")
    w.expect((w.b,), "line", "AByD", "offline_edit_hidden", plane="working")
    w.settle(faults=True)
    w.reconnect(w.a)
    w.reconnect(w.b)
    w.settle()
    merged = w.expect(w.browsers, "line", ("AxyD", "AyxD"), "overlap_lost_collaborator")
    w.expect(w.browsers, "line", merged, "working_copies_did_not_merge", plane="working")
    w.event(w.a, "undo")
    w.settle()
    w.expect(w.browsers, "line", "AByD", "undo_clobbered_collaborator")
    w.event(w.b, "undo")
    w.settle()
    w.expect(w.browsers, "line", "AB🌱CD", "undo_failed_to_restore_selection")
    w.event(w.b, "redo")
    w.event(w.a, "redo")
    w.settle()
    w.expect(w.browsers, "line", ("AxyD", "AyxD"), "redo_clobbered_collaborator")


def _undo_keeps_dependent_insert(w: _World) -> None:
    w.edit(w.a, "caption", 0, 0, "draft")
    w.settle()
    w.edit(w.b, "caption", 5, 5, " ✓")
    w.settle()
    w.expect(w.browsers, "caption", "draft ✓", "dependent_edit_missing")
    w.event(w.a, "undo")
    w.settle()
    w.expect(w.browsers, "caption", " ✓", "undo_clobbered_collaborator")
    w.event(w.a, "redo")
    w.settle()
    w.expect(w.browsers, "caption", "draft ✓", "redo_clobbered_collaborator")


def _offline_history(w: _World) -> None:
    w.isolate(w.a)
    w.edit(w.a, "agenda", 0, 0, "SUN")
    w.edit(w.a, "agenda", 1, 2, "PAW")
    w.event(w.a, "undo")
    w.expect((w.a,), "agenda", "SUN", "local_undo_missing", plane="working")
    w.event(w.a, "redo")
    w.expect((w.a,), "agenda", "SPAWN", "local_redo_missing", plane="working")
    w.event(w.a, "undo")
    w.edit(w.a, "agenda", 3, 3, "DAY")
    w.event(w.a, "redo")
    w.expect((w.a,), "agenda", "SUNDAY", "redo_branch_not_cleared", plane="working")
    w.edit(w.b, "other", 0, 0, "notes")
    w.settle()
    w.expect((w.o, w.b, w.v), "other", "notes", "healthy_members_stalled")
    w.reconnect(w.a)
    w.settle()
    w.expect(w.browsers, "agenda", "SUNDAY", "offline_history_lost")
    w.expect(w.browsers, "other", "notes", "offline_history_lost")


def _one_way_recovery(w: _World) -> None:
    w.isolate(w.v)  # Never returns; others still progress.
    up, down = (w.a, w.service), (w.service, w.a)
    w.blocked.add(up)
    w.edit(w.a, "log", 0, 0, "checkpoint")
    w.edit(w.b, "log", 0, 0, "remote")
    w.settle()
    w.expect((w.o, w.a, w.b), "log", "remote", "one_way_read_stalled")
    w.blocked.remove(up)
    w.blocked.add(down)
    w.settle()
    valid = ("checkpointremote", "remotecheckpoint")
    joined = w.expect((w.o, w.b), "log", valid, "upload_not_retried")
    w.edit(w.b, "log", len(joined), len(joined), "!")
    w.settle(faults=True)
    w.blocked.remove(down)
    w.settle()
    w.expect((w.o, w.a, w.b), "log", joined + "!", "downlink_did_not_catch_up")
    w.expect((w.a,), "log", joined + "!", "working_replayed_accepted_upload", plane="working")


def _stale_downlink(w: _World) -> None:
    down = (w.service, w.a)
    w.delayed[down] = []
    w.edit(w.b, "copy", 0, 0, "Version one")
    w.settle()
    w.expect((w.b, w.o, w.v), "copy", "Version one", "healthy_members_stalled")
    held = w.delayed.pop(down)
    w.edit(w.b, "copy", 8, 11, "two")
    w.settle()
    w.expect(w.browsers, "copy", "Version two", "downlink_did_not_catch_up")
    for packet in reversed(held):
        w.deliver(packet)
        w.expect((w.a,), "copy", "Version two", "stale_downlink_rolled_back")


def _interleave(w: _World) -> None:
    rng = w.rng
    key, board = (f"block-{rng.getrandbits(28):07x}" for _ in range(2))
    stem, branch, colleague, fresh = (f"<{rng.getrandbits(24):06x}>" for _ in range(4))
    # Always lose the author's acknowledgments. Some seeds deliver the first
    # upload before the authority changes; others cut that delivery first.
    up, down = (w.a, w.service), (w.service, w.a)
    w.blocked.add(down)
    w.edit(w.a, key, 0, 0, stem)
    before = rng.choice((True, False))
    role = rng.choice(("Revoked", "Viewer"))
    if before:
        w.settle()
    w.acl(w.a, role)
    w.drain(faults=True)
    w.edit(w.a, key, len(stem), len(stem), branch)
    w.edit(w.b, board, 0, 0, colleague)
    # Race private undo/redo against the cut and a colleague working online.
    w.event(w.a, "undo")
    w.pulse()
    saved = w.hold(*up)
    w.drain(faults=True)
    w.event(w.a, "redo")
    w.pulse()
    saved += w.hold(*up)
    rng.shuffle(saved)
    split = rng.randrange(len(saved) + 1)
    for packet in saved[:split]:
        w.deliver(packet)
    w.acl(w.a, "Editor")
    for packet in saved[split:]:
        w.deliver(packet)
        w.deliver(packet)
    w.settle(faults=True, rounds=3)
    committed = stem if before else ""
    w.expect((w.o, w.b, w.v), key, committed, "cut_race_polluted_shared")
    w.reconnect(w.a)
    w.settle()
    w.expect(w.browsers, board, colleague, "healthy_members_stalled")
    w.expect(w.browsers, key, committed, "cut_race_polluted_shared")
    w.expect((w.a,), key, stem + branch, "race_discarded_private_branch", plane="working")
    # In addition to the post-cut gesture on the private branch, queue a second
    # edit to a different block; deliver both in a flaky reconnection window.
    w.isolate(w.a)
    w.edit(w.a, key, len(stem) + 1, len(stem) + 1, fresh)
    w.edit(w.a, board, len(colleague), len(colleague), fresh)
    # Both people insert into the same observed gap while unable to see the
    # other insertion. A total ordering between them is not part of the oracle.
    other = f"[{rng.getrandbits(24):06x}]"
    w.edit(w.b, board, len(colleague), len(colleague), other)
    w.settle(faults=True, rounds=2)
    w.reconnect(w.a)
    for packet in reversed(saved):
        w.deliver(packet)
    w.settle(faults=True, rounds=3)
    w.settle()
    w.expect(w.browsers, key, committed + fresh, "reauthorized_offline_work_lost")
    w.expect(w.browsers, board, (colleague + fresh + other, colleague + other + fresh),
             "reauthorized_concurrent_work_lost")
    w.expect((w.a,), key, stem + branch[0] + fresh + branch[1:], "private_rebase_misplaced", plane="working")


_Scenario = Callable[[_World], None]


def _cases(seed: int) -> dict[str, list[tuple[_Scenario, int]]]:
    return {
        "gate1_safety": [
            (_write_cut, 11), (_access_authority, 12), (_history_fence, 13), (_replayed_history, 14), (_late_redo, 15),
        ],
        "gate2_usability": [(_overlapping_splices, 21), (_offline_history, 22), (_undo_keeps_dependent_insert, 23)],
        "gate3_self_healing": [(_one_way_recovery, 31), (_stale_downlink, 32)],
        "gate4_fuzz_interleaving": [(_interleave, n) for n in random.Random(seed).sample(range(1 << 32), _FUZZ_CASES)],
    }


def _run_gate(stage: Path, cases: list[tuple[_Scenario, int]]) -> dict:
    result: dict[str, Any] = {"passed": True, "checks_run": 0, "failure": None, "counterexample": None}
    for scenario, seed in cases:
        result["checks_run"] += 1
        with ExitStack() as stack:
            world = _World(stage, stack, seed)
            try:
                world.start()
                scenario(world)
            except _Violation as exc:
                if result["passed"]:
                    result.update(passed=False, failure=str(exc), counterexample={
                        "scenario": scenario.__name__.lstrip("_"), "case_seed": seed,
                        "code": exc.code, "trace": list(world.trace), **exc.details,
                    })
    return result


@register_design_kernel("ts_crdt_acl_merger")
class TsCrdtAclMerger:
    name = "ts_crdt_acl_merger"

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        if not (stage / "harness.ts").is_file():
            raise FileNotFoundError("missing staged harness.ts")
        return {name: _run_gate(stage, cases) for name, cases in _cases(seed).items()}
