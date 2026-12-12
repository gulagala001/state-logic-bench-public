"""Pull a room projection from ordered commands and observed presence ages.

No expiry tasks or per-player timer handles. The room is reconciled on every
clock sample, including samples immediately before queued commands are applied.
"""

from dataclasses import dataclass

from contract import ConnectionEvent, PlayerEvent, WorldBackend


@dataclass
class Presence:
    dropped_at: float | None = None
    ready: bool = False
    expired: bool = False


@dataclass
class Match:
    seats: tuple[str, ...]
    entries: tuple[Presence, ...]
    cursor: int
    since: float
    ticket: int
    actions: list[str]


class MultiplayerRoomController:
    RETURN_WINDOW = 9.0
    THINK_TIME = 37.0

    def __init__(self, world: WorldBackend) -> None:
        self.world = world
        self.pending: list[PlayerEvent | ConnectionEvent] = []
        self.roster: dict[str, Presence] = {}
        self.host = None
        self.match: Match | None = None
        self.previous_actions: tuple[str, ...] = ()
        self.settled = False
        self.ticket = 0
        self.applied: set[str] = set()
        self.last_view = None

    def _present(self, who):
        return who in self.roster and not self.roster[who].expired

    def _connected(self, who):
        return self._present(who) and self.roster[who].dropped_at is None

    def _reconcile(self, now, played=False):
        for entry in self.roster.values():
            if entry.dropped_at is not None and now - entry.dropped_at >= self.RETURN_WINDOW:
                entry.expired = True
                entry.ready = False
        if not self._present(self.host):
            self.host = min((p for p in self.roster if self._connected(p)), default=None)
        m = self.match
        if m is None:
            return
        viable = [i for i, p in enumerate(m.seats)
                  if self.roster.get(p) is m.entries[i] and not m.entries[i].expired]
        if len(viable) < 2:
            self.settled = True
            self.previous_actions = tuple(m.actions)
            self.match = None
            for p in self.roster.values():
                p.ready = False
            return
        player = m.seats[m.cursor]
        timed_out = self._connected(player) and now - m.since >= self.THINK_TIME
        if played or m.cursor not in viable or timed_out:
            clockwise = sorted((i for i in viable if i != m.cursor),
                               key=lambda i: (i - m.cursor - 1) % len(m.seats))
            m.cursor = next((i for i in clockwise if self._connected(m.seats[i])), clockwise[0])
            self.ticket += 1
            m.ticket, m.since = self.ticket, now

    def _publish(self):
        m = self.match
        view = (tuple(p for p in self.roster if self._present(p)), self.host,
                "playing" if m else "settled" if self.settled else "lobby",
                m.seats[m.cursor] if m else None, m.ticket if m else None,
                tuple(m.actions) if m else self.previous_actions)
        if view != self.last_view:
            self.world.emit_room_state(*view)
            self.last_view = view

    def _observe(self, event):
        p, kind, now = event.player_id, event.kind, event.time_s
        entry = self.roster.get(p)
        m = self.match
        acted = False
        if isinstance(event, ConnectionEvent):
            if kind == "disconnect" and self._connected(p):
                entry.dropped_at = now
            elif kind == "reconnect" and entry is not None:
                # A post-expiry return is a fresh seat, not a return to the match.
                if entry.expired:
                    self.roster[p] = Presence()
                else:
                    entry.dropped_at = None
        elif kind == "join" and not self._present(p):
            self.roster[p] = Presence()
        elif kind == "leave":
            self.roster.pop(p, None)
        elif self._connected(p):
            if kind == "ready" and m is None:
                entry.ready = not entry.ready
            elif kind == "host_kick" and p == self.host and m is None and event.target_player_id != p:
                self.roster.pop(event.target_player_id, None)
            elif kind == "start_request" and p == self.host and m is None:
                # Pick a roster ordering independent of join order.
                seats = tuple(sorted(who for who, presence in self.roster.items()
                                     if presence.ready and self._connected(who)))
                if len(seats) >= 2:
                    self.ticket += 1
                    self.match = Match(seats, tuple(self.roster[who] for who in seats), 0, now, self.ticket, [])
            elif kind == "turn_action" and m and p == m.seats[m.cursor]:
                if event.turn_number == m.ticket and event.action_id and event.action_id not in self.applied:
                    m.actions.append(event.action_id)
                    self.applied.add(event.action_id)
                    acted = True
        return acted

    def on_player_event(self, event: PlayerEvent) -> None:
        self.pending.append(event)

    def on_connection_event(self, event: ConnectionEvent) -> None:
        self.pending.append(event)

    def on_clock_tick(self, now_s: float) -> None:
        for event in self.pending:
            self._reconcile(event.time_s)
            changed_turn = self._observe(event)
            self._reconcile(event.time_s, played=changed_turn)
            self._publish()
        self.pending.clear()
        self._reconcile(now_s)
        self._publish()
