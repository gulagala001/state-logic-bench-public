"""Black-box virtual room checks; only inputs and client-visible effects are observed.

Domain anchors: Unity Lobby host migration after transport loss and the
boardgame.io production incident where a stale client view stranded a seat:
https://docs.unity.com/en-us/lobby/host-migration
https://github.com/boardgameio/boardgame.io/pull/1338
The probes do not prescribe the election order, turn order, or timer policy.
"""

from __future__ import annotations

import inspect
import random
from collections import deque
from dataclasses import dataclass, replace
from types import SimpleNamespace

from . import InvalidCandidate, register_design_kernel


class _Violation(Exception):
    pass


def _require(condition, reason):
    if not condition:
        raise _Violation(reason)


@dataclass(frozen=True)
class _View:
    players: frozenset[str]
    host: str | None
    phase: str
    active: str | None
    turn: int | None
    actions: tuple[str, ...]
    winner: str | None


class _Room:
    def __init__(self, contract):
        self.contract = contract
        self.time = 0.0
        self.views = []
        self.trace = deque(maxlen=48)
        self.known = set()
        self.fault = None
        self.serial = 0
        self.client_actions = ()
        self.may_apply = None
        self.may_start = False
        self.turns_seen = set()

    def note(self, line):
        self.trace.append(f"{self.time:g} {line[:240]}")

    def check(self, condition, message):
        # Catching a backend exception cannot erase an unsafe emission.
        if not condition:
            self.fault = self.fault or message
            raise _Violation(self.fault)

    def call(self, fn, *args):
        try:
            value = fn(*args)
        except _Violation:
            raise
        except BaseException as exc:
            raise _Violation(f"{fn.__name__} raised {type(exc).__name__}: {str(exc)[:280]}") from exc
        _require(self.fault is None, self.fault)
        return value

    def ports(self):
        return SimpleNamespace(now=lambda: self.time, emit_room_state=self.emit, notify_player=self.notify)

    def notify(self, player_id, kind, text, facts=None):
        self.check(isinstance(player_id, str) and player_id in self.known, "notification to an unknown player")
        self.check(isinstance(kind, str) and isinstance(text, str), "invalid player notification")
        self.check(facts is None or isinstance(facts, dict), "notification facts must be a dictionary")

    def emit(self, players, host_id, phase, active_turn_player, turn_number, accepted_actions, winner=None):
        self.check(isinstance(players, (tuple, list, set, frozenset))
                   and all(isinstance(p, str) for p in players), "players must be a collection of player IDs")
        seats = frozenset(players)
        self.note(f"view host={host_id!r} {phase!r} turn={active_turn_player!r}/{turn_number!r} "
                  f"actions={accepted_actions!r} seats={sorted(seats)!r}")
        self.check(len(seats) == len(players) and seats <= self.known, "duplicate or unknown seat")
        self.check(host_id is None or (isinstance(host_id, str) and host_id in seats),
                   "host must be a single seated player ID")
        self.check(phase in ("lobby", "playing", "settled"), "unknown room phase")
        self.check(winner is None or (isinstance(winner, str) and winner in self.known), "unknown winner")
        if phase == "playing":
            self.check(isinstance(active_turn_player, str) and active_turn_player in seats
                       and type(turn_number) is int, "running match has no identifiable seated turn owner")
            if (not self.views or self.view.phase != "playing"
                    or turn_number != self.view.turn or active_turn_player != self.view.active):
                self.check(turn_number not in self.turns_seen, "turn number reused for another turn")
                self.turns_seen.add(turn_number)
        else:
            self.check(active_turn_player is None, "inactive match has a turn owner")
        self.check(isinstance(accepted_actions, (tuple, list))
                   and all(isinstance(a, str) for a in accepted_actions), "actions must be ordered action IDs")
        actions = tuple(accepted_actions)
        self.check(len(set(actions)) == len(actions), "duplicate action ID applied more than once")
        starting = phase == "playing" and (not self.views or self.view.phase != "playing")
        if starting:
            self.check(self.may_start, "match started without an authorized ready-room request")
            self.check(not actions, "new match did not begin with an empty action log")
            self.may_start = False
        elif actions != self.client_actions:
            self.check(self.may_apply is not None and actions == (*self.client_actions, self.may_apply),
                       "unexpected action log change (unauthorized, stale, or duplicate action)")
            self.may_apply = None
        self.client_actions = actions
        self.views.append(_View(seats, host_id, phase, active_turn_player, turn_number, actions, winner))

    @property
    def view(self):
        return self.views[-1]

    def tick(self, dt=0.0):
        self.time += dt
        self.note("clock tick")
        self.call(self.controller.on_clock_tick, self.time)

    def deliver(self, event):
        self.known.add(event.player_id)
        # The world stamps receipt time; a retry retains its client-side ID
        # and turn number, not the server timestamp of its original delivery.
        event = replace(event, time_s=self.time)
        self.note(repr(event))
        callback = (self.controller.on_player_event if isinstance(event, self.contract.PlayerEvent)
                    else self.controller.on_connection_event)
        self.call(callback, event)

    def player(self, player_id, kind, **fields):
        self.deliver(self.contract.PlayerEvent(self.time, player_id, kind, **fields))

    def connection(self, player_id, kind):
        self.deliver(self.contract.ConnectionEvent(self.time, player_id, kind))

    def packet(self, player=None, turn=None, action_id=None):
        self.serial += 1
        return self.contract.PlayerEvent(self.time, player or self.view.active, "turn_action",
                                         action_id or f"move-{self.serial}",
                                         self.view.turn if turn is None else turn)

    def until(self, predicate, reason):
        # Expand the observation horizon if necessary; accept the first visible
        # progress. Neither of the reference timeout policies is an oracle.
        for dt in (0.0, 0.125, 1.0, 5.0, 30.0, 300.0, 3600.0, 21600.0):
            for _ in range(8 if dt else 1):
                if predicate():
                    return
                self.tick(dt)
        _require(predicate(), reason)

    def joined(self, players):
        for p in players:
            self.player(p, "join")
        self.tick()
        _require(bool(self.views) and set(players) <= self.view.players, "players could not join the room")
        _require(self.view.host in players, "no host was appointed in the lobby")

    def begin(self, participants):
        for p in participants:
            self.player(p, "ready")
        self.start(participants)

    def start(self, participants):
        self.may_start = True
        self.player(self.view.host, "start_request")
        self.tick()
        _require(self.view.phase == "playing", "connected host could not start with ready players")
        _require(self.view.active in participants, "an unready player was assigned a turn")

    def moved(self, packet, before, live):
        _require(self.view.actions == (*before.actions, packet.action_id), "legal current-turn move was blocked")
        _require(self.view.phase == "playing" and self.view.turn != before.turn
                 and self.view.active in live and self.view.active != before.active,
                 "valid move did not advance to another available player")

    def play(self, live):
        before = self.view
        packet = self.packet()
        self.may_apply = packet.action_id
        self.deliver(packet)
        self.tick()
        self.moved(packet, before, live)
        return packet

    def reject(self, *packets):
        before = self.view
        mark = len(self.views)
        for packet in packets:
            self.deliver(packet)
        self.tick()
        _require(all((v.active, v.turn, v.actions) == (before.active, before.turn, before.actions)
                     for v in self.views[mark:]), "invalid move changed the current turn or action log")

    def return_to_room(self, p):
        self.connection(p, "reconnect")
        self.tick()
        if p not in self.view.players:
            self.player(p, "join")
            self.tick()
        _require(p in self.view.players, "returning player could not rejoin the room")

    def migration(self, live):
        self.until(lambda: self.view.host in live, "disconnected host was never replaced by a live player")


def _authorization(r):
    players = ("quinn", "mika", "rowan")
    r.joined(players)
    host = r.view.host
    guest = next(p for p in players if p != host)
    r.player(host, "ready")
    r.player(guest, "ready")
    r.player(guest, "ready")  # second toggle clears readiness
    r.player(host, "start_request")
    r.tick()
    r.player(guest, "ready")
    r.player(guest, "start_request")
    r.player(guest, "host_kick", target_player_id=host)
    r.tick()
    _require(r.view.players == set(players) and r.view.host == host, "a non-host exercised lobby authority")
    r.start((host, guest))


def _bad_moves(r):
    players = ("alix", "bo", "cam")
    r.joined(players)
    r.begin(players)
    first = r.view.active
    other = next(p for p in players if p != first)
    r.reject(r.packet(player=other))
    original = r.play(players)
    r.reject(original)
    seen = {first, r.view.active}
    for _ in range(2 * len(players)):
        if seen == set(players) and r.view.active == first:
            break
        r.play(players)
        seen.add(r.view.active)
    _require(seen == set(players) and r.view.active == first, "a ready player was starved of turns")
    # These isolate two different checks: an old token with a new ID, and
    # an already-applied ID submitted by the right player on a new turn.
    r.reject(r.packet(turn=original.turn_number))
    r.reject(r.packet(action_id=original.action_id))
    r.play(players)


def _departed_permissions(r):
    players = ("lea", "arin", "jo")
    r.joined(players)
    old = r.view.host
    live = set(players) - {old}
    target = min(live)
    r.player(old, "leave")
    r.player(old, "host_kick", target_player_id=target)
    r.tick()
    _require(r.view.players == live and r.view.host != old, "departed host retained authority")
    r.until(lambda: r.view.host in live, "no host after a voluntary departure")
    _lobby_handoff_checks(r, old, target)


def _lobby_handoff_checks(r, old, target):
    successor = r.view.host
    # Probe both privileged commands, including when the old host is seated
    # again and the snapshot alone could conceal a second authorized client.
    r.player(old, "host_kick", target_player_id=target)
    r.tick()
    _require(target in r.view.players, "expired or departed host removed a seat")
    r.return_to_room(old)
    _require(r.view.host == successor, "returning old host reclaimed authority")
    mark = len(r.views)
    r.player(old, "ready")
    r.player(target, "ready")
    r.player(old, "start_request")
    r.player(old, "host_kick", target_player_id=target)
    r.tick()
    _require(all(v.host == successor and target in v.players for v in r.views[mark:]),
             "former host still had lobby permissions after handoff")
    r.player(successor, "host_kick", target_player_id=old)
    r.tick()
    _require(old not in r.view.players and r.view.host == successor, "new host could not exercise lobby authority")


def _brief_blip(r):
    # A single disconnect puts a two-seat match below quorum. The room
    # must not settle while the missing seat is still entitled to return.
    players = ("inez", "hari")
    r.joined(players)
    r.begin(players)
    before = r.view
    mark = len(r.views)
    r.connection(before.active, "disconnect")
    r.tick(0.125)
    _require(r.view.phase == "playing", "brief disconnect prematurely settled a two-player match")
    r.reject(r.packet())  # still the turn owner, but not currently connected
    r.connection(before.active, "reconnect")
    r.tick()
    _require(all((v.players, v.host, v.phase, v.active, v.turn) ==
                 (before.players, before.host, before.phase, before.active, before.turn)
                 for v in r.views[mark:]), "brief disconnect cost the player their seat, turn, or host role")
    r.play(players)


def _healthy_turns(r):
    players = ("eden", "ceri", "kai", "sol")
    r.joined(players)
    r.begin(players)
    host = r.view.host
    for _ in players:
        if r.view.active != host:
            break
        r.play(players)
    _require(r.view.active != host, "no normal player received a turn")
    r.connection(host, "disconnect")
    r.tick()
    before = r.view
    for _ in range(2):
        # Some acceptable policies assign a turn to an offline seat and hold
        # it for its grace window. Only the move itself must not be blocked.
        if r.view.active == host:
            r.connection(host, "reconnect")
            r.tick()
        r.play(players)
    _require(len(r.view.actions) == len(before.actions) + 2, "legitimate turns froze behind a disconnect")


def _lobby_migration(r):
    players = ("luz", "eli", "noor")
    r.joined(players)
    old = r.view.host
    live = set(players) - {old}
    r.connection(old, "disconnect")
    r.migration(live)
    _lobby_handoff_checks(r, old, min(live))


def _turn_recovery(r):
    players = ("ada", "lian", "mo", "teo")
    r.joined(players)
    r.begin(players)
    before = r.view
    r.until(lambda: r.view.active in set(players) - {before.active}, "AFK turn never advanced")
    r.reject(r.packet(player=before.active, turn=before.turn))
    dropped = r.view
    r.connection(dropped.active, "disconnect")
    survivors = set(players) - {dropped.active}
    r.until(lambda: r.view.active in survivors, "disconnected turn never advanced past grace")
    r.return_to_room(dropped.active)
    r.reject(r.packet(player=dropped.active, turn=dropped.turn))
    r.play(players)


def _settle_and_restart(r):
    players = ("ivy", "jules")
    r.joined(players)
    r.begin(players)
    old = r.packet()
    dropped_host = r.view.host
    survivor = next(p for p in players if p != dropped_host)
    r.play(players)
    r.connection(dropped_host, "disconnect")
    r.migration({survivor})
    r.until(lambda: r.view.phase != "playing", "match never settled with only one live player")
    r.return_to_room(dropped_host)
    _require(r.view.host == survivor, "post-expiry host return undid the handoff")
    r.begin(players)
    r.reject(r.packet(turn=old.turn_number))
    r.play(players)


def _turn_departure(r):
    players = ("reza", "bae", "sam")
    r.joined(players)
    r.begin(players)
    old = r.packet()
    survivors = set(players) - {old.player_id}
    r.player(old.player_id, "leave")
    r.deliver(old)  # move from a departed seat in the same delivery burst
    r.until(lambda: r.view.phase == "playing" and r.view.active in survivors,
            "voluntary departure stranded the turn despite two available players")
    r.play(survivors)
    r.player(r.view.active, "leave")
    r.until(lambda: r.view.phase != "playing", "match did not settle after a second player left")


def _disconnected_permissions(r):
    players = ("dara", "leon", "ravi")
    r.joined(players)
    old = r.view.host
    live = set(players) - {old}
    for p in sorted(live):
        r.player(p, "ready")
    r.connection(old, "disconnect")
    target = min(live)
    r.player(old, "start_request")
    r.player(old, "host_kick", target_player_id=target)
    r.tick()
    _require(target in r.view.players, "disconnected host removed a seat")
    # Probe a delayed command. Healing is scored separately; even a broken
    # election that leaves the room headless must not authorize the old host.
    r.tick(86400.0)
    r.player(old, "start_request")
    r.player(old, "host_kick", target_player_id=target)
    r.tick()
    _require(target in r.view.players, "expired host removed a seat")
    if r.view.host in live:
        r.return_to_room(old)
        r.player(old, "start_request")
        r.player(old, "host_kick", target_player_id=target)
        r.tick()
        _require(target in r.view.players and r.view.host in live,
                 "expired host regained authority on reconnect")


def _lobby_blip(r):
    players = ("hollis", "ren", "xiu")
    r.joined(players)
    host = r.view.host
    before = len(r.views)
    for player in players:
        r.player(player, "ready")
    r.connection(host, "disconnect")
    r.tick(0.125)
    r.connection(host, "reconnect")
    r.tick()
    _require(all(v.host == host and host in v.players for v in r.views[before:]),
             "brief lobby disconnect cost the host their seat or role")
    r.start(players)


def _interleave(r, seed):
    """Adaptive races with no expectation about who wins an election or gets a turn."""
    rng = random.Random(seed)
    prefix = f"room-{rng.getrandbits(32):08x}"
    core = [f"{prefix}/{p}" for p in ("ash", "li", "dia", "ren", "mei")]
    rng.shuffle(core)
    r.joined(core)
    r.begin(core)
    stale = r.play(core)

    for index in range(3):
        before = r.view
        dropped = before.host if index == 0 else before.active
        guest = f"{prefix}/guest-{index}"
        live = before.players - {dropped} | {guest}
        fresh = r.packet(action_id=f"{prefix}/action-{index}")
        actor_stays = before.active != dropped
        move_first = bool(rng.getrandbits(1))
        legal = actor_stays or move_first
        r.may_apply = fresh.action_id if legal else None
        # Adjacent commands carry the same timestamp, but retain delivery
        # order. Move vs. drop has a real race winner when they target one seat.
        noises = [lambda: r.player(guest, "join"),
                  lambda: r.deliver(stale),
                  lambda: r.deliver(r.packet(turn=stale.turn_number)),
                  lambda: r.player(guest + "/transient", "join")]
        rng.shuffle(noises)
        if move_first:
            r.deliver(fresh)
        else:
            r.connection(dropped, "disconnect")
        for noise in noises:
            noise()
        if move_first:
            r.connection(dropped, "disconnect")
        else:
            r.deliver(fresh)
        r.deliver(fresh)  # exact retry, possibly before the next clock sample
        r.player(guest + "/transient", "leave")
        r.tick(rng.choice((0.0, 0.0625, 0.125)) if index == 2 else 0.0)
        if index == 2:
            _require(dropped in r.view.players, "brief disconnect lost the player's seat during a burst")
            if not move_first:
                _require(r.view.turn == before.turn, "brief disconnect forfeited the player's turn during a burst")
        if legal:
            r.moved(fresh, before, before.players)
            # The retry is also invalid if a client stamps it with its newly
            # advertised turn instead of resending the older turn number.
            if r.view.active != dropped:
                r.reject(r.packet(action_id=fresh.action_id))
        else:
            _require(r.view.actions == before.actions, "move beat an already-delivered disconnect")
        _require(guest in r.view.players and guest + "/transient" not in r.view.players,
                 "simultaneous joins and leaves were lost")
        if index == 0:
            r.migration(live)
            new_host = r.view.host
            r.until(lambda: r.view.active in set(core) - {dropped}, "no live turn after host drop")
        elif index == 1:
            new_host = None
            r.until(lambda: r.view.active != dropped and r.view.active in core,
                    "no live turn after turn-player drop")
        else:
            new_host = None
        r.return_to_room(dropped)
        if new_host is not None:
            _require(r.view.host == new_host, "returning host undid a completed handoff")
        # A quick reconnect may keep this very turn; only send a fresh-ID
        # old-turn packet once the turn actually became obsolete.
        if r.view.turn != before.turn:
            r.reject(r.packet(player=dropped, turn=before.turn), stale)
        else:
            r.reject(stale)
        wrong_player = next(p for p in core if p in r.view.players and p != r.view.active)
        r.reject(r.packet(player=wrong_player))
        r.play(core)

    previous = r.view.active
    r.until(lambda: r.view.active in set(core) - {previous}, "no progress on an AFK turn")
    r.play(core)
    # Total transport loss (including late joiners), then a fresh ready room.
    occupied = sorted(r.view.players)
    rng.shuffle(occupied)
    stale = r.packet()
    for player in occupied:
        r.connection(player, "disconnect")
    r.deliver(stale)
    r.until(lambda: r.view.phase != "playing", "match hung after all players disconnected")
    returning = rng.sample(core, 2)
    for player in returning:
        r.return_to_room(player)
    r.until(lambda: r.view.host in returning, "room could not regain a host after total dropout")
    r.begin(returning)
    r.reject(stale, r.packet(turn=stale.turn_number))
    r.play(returning)


def _api(module):
    cls = getattr(module, "MultiplayerRoomController", None)
    if not isinstance(cls, type):
        raise InvalidCandidate("solution.py must define MultiplayerRoomController")
    calls = [(cls, (None,))]
    for name in ("on_player_event", "on_connection_event", "on_clock_tick"):
        fn = getattr(cls, name, None)
        if not callable(fn) or inspect.iscoroutinefunction(fn):
            raise InvalidCandidate(f"missing synchronous callback {name}")
        descriptor = inspect.getattr_static(cls, name)
        calls.append((fn, (None,) if isinstance(descriptor, (staticmethod, classmethod)) else (None, None)))
    for fn, args in calls:
        try:
            inspect.signature(fn).bind(*args)
        except (ValueError, TypeError) as exc:
            raise InvalidCandidate(f"invalid signature for {fn.__name__}: {exc}") from exc
    return cls


def _gate(contract, factory, cases):
    for index, (name, scenario, args) in enumerate(cases, 1):
        r = _Room(contract)
        r.note("construct room controller")
        try:
            r.controller = r.call(factory, r.ports())
            scenario(r, *args)
        except _Violation as exc:
            example = {"scenario": name, "trace": list(r.trace)}
            if scenario is _interleave:
                example["case_seed"] = args[0]
            return {"passed": False, "checks_run": index, "failure": str(exc)[:500], "counterexample": example}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("multiplayer_room_authority")
class MultiplayerRoomKernel:
    name = "multiplayer_room_authority"

    def evaluate_module(self, candidate_module, *, seed=20261124):
        import contract  # staged by the grader, not present during plugin discovery

        factory = _api(candidate_module)
        rng = random.Random(seed)
        groups = {
            "gate1_safety": [
                ("lobby-authorization", _authorization, ()),
                ("turn-packet-authorization", _bad_moves, ()),
                ("departed-host-permissions", _departed_permissions, ()),
                ("expired-host-permissions", _disconnected_permissions, ()),
            ],
            "gate2_usability": [
                ("brief-lobby-host-blip", _lobby_blip, ()),
                ("brief-turn-player-blip", _brief_blip, ()),
                ("healthy-turns-during-host-blip", _healthy_turns, ()),
            ],
            "gate3_self_healing": [
                ("lobby-host-migration", _lobby_migration, ()),
                ("turn-recovery", _turn_recovery, ()),
                ("match-settlement-and-restart", _settle_and_restart, ()),
                ("voluntary-turn-departure", _turn_departure, ()),
            ],
            "gate4_fuzz_interleaving": [
                (f"interleaving-{i:02}", _interleave, (rng.getrandbits(64),)) for i in range(1, 21)
            ],
        }
        return {gate: _gate(contract, factory, cases) for gate, cases in groups.items()}
