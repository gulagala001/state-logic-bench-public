"""Callback-driven singleflight table; a purge fences an entire generation."""

from dataclasses import dataclass, field
from heapq import heappop, heappush

from contract import OriginResponse, WorldBackend


@dataclass
class _Key:
    generation: int = 0
    body: str | None = None
    fresh_until: float = 0
    serve_until: float = 0
    flight: str | None = None
    waiting: list[str] = field(default_factory=list)
    misses: int = 0
    retry_at: float = 0


@dataclass(frozen=True)
class _Flight:
    key: str
    generation: int
    deadline: float


class EdgeCache:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world
        self.keys: dict[str, _Key] = {}
        self.flights: dict[str, _Flight] = {}
        self.deadlines: list[tuple[float, str]] = []

    def _start(self, key: str, slot: _Key, now: float) -> None:
        if slot.flight is None and now >= slot.retry_at:
            fetch = self.world.start_origin_fetch(key)
            slot.flight = fetch
            deadline = now + self.world.origin_timeout_s
            self.flights[fetch] = _Flight(key, slot.generation, deadline)
            heappush(self.deadlines, (deadline, fetch))

    def _answer(self, slot: _Key, body: str | None) -> None:
        waiters, slot.waiting = slot.waiting, []
        for request in waiters:
            self.world.reply_client(request, body)

    def _failed(self, slot: _Key, now: float) -> None:
        slot.misses += 1
        slot.retry_at = now + min(8.0, 0.5 * 2 ** min(slot.misses - 1, 4))
        self._answer(slot, slot.body if now < slot.serve_until else None)

    def _expire(self, slot: _Key, now: float) -> None:
        fetch = slot.flight
        if fetch is not None and self.flights[fetch].deadline <= now:
            del self.flights[fetch]
            slot.flight = None
            self.world.cancel_origin_fetch(fetch)
            self._failed(slot, now)

    def on_client_request(self, request_id: str, key: str) -> None:
        slot = self.keys.setdefault(key, _Key())
        now = self.world.now()
        self._expire(slot, now)
        if slot.body is not None and now < slot.serve_until:
            self.world.reply_client(request_id, slot.body)
            if now >= slot.fresh_until:
                self._start(key, slot, now)
        elif now < slot.retry_at:
            self.world.reply_client(request_id, None)
        else:
            slot.waiting.append(request_id)
            self._start(key, slot, now)

    def on_origin_result(self, fetch_id: str, response: OriginResponse | None) -> None:
        flight = self.flights.pop(fetch_id, None)
        if flight is None:
            return
        slot = self.keys[flight.key]
        if flight.generation != slot.generation or fetch_id != slot.flight:
            return
        slot.flight = None
        now = self.world.now()
        if response is None or now >= flight.deadline:
            self._failed(slot, now)
            return
        slot.body = response.body
        slot.fresh_until = now + response.fresh_s
        slot.serve_until = slot.fresh_until + response.grace_s
        slot.misses = 0
        slot.retry_at = now
        self._answer(slot, response.body)

    def on_purge(self, key: str) -> None:
        slot = self.keys.setdefault(key, _Key())
        slot.generation += 1
        slot.body = None
        slot.fresh_until = slot.serve_until = 0
        slot.misses = 0
        slot.retry_at = self.world.now()
        if slot.flight is not None:
            retired, slot.flight = slot.flight, None
            # Leave the old identity until its callback or deadline.
            self.world.cancel_origin_fetch(retired)
        self._answer(slot, None)

    def on_clock_tick(self, now_s: float) -> None:
        while self.deadlines and self.deadlines[0][0] <= now_s:
            _, fetch = heappop(self.deadlines)
            flight = self.flights.get(fetch)
            if flight is not None:
                slot = self.keys[flight.key]
                if flight.generation == slot.generation and fetch == slot.flight:
                    self._expire(slot, now_s)
                else:
                    del self.flights[fetch]  # orphaned by a purge
