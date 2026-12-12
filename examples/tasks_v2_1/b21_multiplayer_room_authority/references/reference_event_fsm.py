"""Push authority changes from commands and one-shot timer events."""

from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count

from contract import ConnectionEvent, PlayerEvent, WorldBackend


@dataclass
class Seat:
    ready: bool = False
    disconnect_timer: int | None = None


class MultiplayerRoomController:
    GRACE = 6.0
    MOVE_TIME = 24.0

    def __init__(self, world: WorldBackend) -> None:
        self.world = world
        self.seats: dict[str, Seat] = {}
        self.returning: set[str] = set()
        self.host = None
        self.phase = "lobby"
        self.ring: list[str] = []
        self.active = None
        self.epoch = 0
        self.turn_due = False
        self.actions: list[str] = []
        self.used: set[str] = set()
        self.timers = []
        self.serial = count()
        self.published = None

    def _publish(self):
        state = (tuple(self.seats), self.host, self.phase, self.active,
                 self.epoch if self.active is not None else None, tuple(self.actions))
        if state != self.published:
            self.world.emit_room_state(*state)
            self.published = state

    def _online(self, player):
        return player in self.seats and self.seats[player].disconnect_timer is None

    def _fill_host(self):
        if self.host is None:
            self.host = next((p for p in self.seats if self._online(p)), None)

    def _arm(self, deadline, kind, value):
        token = next(self.serial)
        heappush(self.timers, (deadline, token, kind, value))
        return token

    def _begin_turn(self, player, now):
        self.active = player
        self.epoch += 1
        self.turn_due = False
        self._arm(now + self.MOVE_TIME, "turn", self.epoch)

    def _rotate(self, order, now):
        if len(self.ring) < 2:
            self.phase = "settled"
            self.ring.clear()
            self.active = None
            for seat in self.seats.values():
                seat.ready = False
        else:
            others = [p for p in order if p != self.active]
            player = next((p for p in others if self._online(p)), others[0])
            self._begin_turn(player, now)

    def _after_active(self):
        i = self.ring.index(self.active)
        return self.ring[i + 1:] + self.ring[:i + 1]

    def _remove(self, player, now):
        del self.seats[player]
        if player == self.host:
            self.host = None
        if player in self.ring:
            was_turn = player == self.active
            order = self._after_active()[:-1] if was_turn else []
            self.ring.remove(player)
            if was_turn or len(self.ring) < 2:
                self._rotate(order, now)

    def _drain(self, now):
        expired = []
        while self.timers and self.timers[0][0] <= now:
            _, token, kind, value = heappop(self.timers)
            if kind == "turn":
                if self.phase == "playing" and value == self.epoch:
                    self.turn_due = True
            elif value in self.seats and self.seats[value].disconnect_timer == token:
                expired.append(value)
        for player in expired:
            self.returning.add(player)
            self._remove(player, now)
        if self.active is not None and self.turn_due and self._online(self.active):
            self._rotate(self._after_active(), now)
        self._fill_host()
        self._publish()

    def on_player_event(self, event: PlayerEvent) -> None:
        now = self.world.now()
        self._drain(now)
        player = event.player_id
        if event.kind == "join":
            if player not in self.seats:
                self.seats[player] = Seat()
                self.returning.discard(player)
        elif event.kind == "leave":
            self.returning.discard(player)
            if player in self.seats:
                self._remove(player, now)
        elif self._online(player):
            if event.kind == "ready" and self.phase != "playing":
                self.seats[player].ready = not self.seats[player].ready
            elif event.kind == "start_request" and player == self.host and self.phase != "playing":
                ready = [p for p, seat in self.seats.items() if seat.ready and self._online(p)]
                if len(ready) >= 2:
                    self.phase = "playing"
                    self.ring = ready
                    self.actions = []
                    self._begin_turn(ready[0], now)
            elif event.kind == "host_kick" and player == self.host and self.phase != "playing":
                victim = event.target_player_id
                if victim in self.seats and victim != player:
                    self._remove(victim, now)
            elif event.kind == "turn_action" and self.phase == "playing":
                if (player == self.active and event.turn_number == self.epoch
                        and event.action_id and event.action_id not in self.used):
                    self.actions.append(event.action_id)
                    self.used.add(event.action_id)
                    self._rotate(self._after_active(), now)
        self._fill_host()
        self._publish()

    def on_connection_event(self, event: ConnectionEvent) -> None:
        now = self.world.now()
        self._drain(now)
        player = event.player_id
        if event.kind == "disconnect" and self._online(player):
            self.seats[player].disconnect_timer = self._arm(now + self.GRACE, "drop", player)
        elif event.kind == "reconnect":
            if player in self.seats:
                self.seats[player].disconnect_timer = None
                if self.active == player and self.turn_due:
                    self._rotate(self._after_active(), now)
            elif player in self.returning:
                self.returning.remove(player)
                self.seats[player] = Seat()
        self._fill_host()
        self._publish()

    def on_clock_tick(self, now_s: float) -> None:
        self._drain(now_s)
