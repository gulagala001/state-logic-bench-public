"""Tick-batched window barriers, voted on by current participation leases.

Inputs are folded in delivery order. Each reconciliation freezes membership,
then seeks certificates that cover window ends. A reclaimed lease's votes
cannot count for a reader's next appearance, even with the same source ID.
"""

from collections import defaultdict
from dataclasses import dataclass
from itertools import count

from contract import Event, SourceSignal, WorldBackend


LEASE_MS = 85_000


@dataclass
class _Lease:
    token: int
    heard_at: int


class WindowController:
    def __init__(self, world: WorldBackend) -> None:
        self._world = world
        self._width = world.window_width_ms
        self._inbox = []
        self._members: dict[str, _Lease] = {}
        self._tokens = count()
        self._votes: dict[int, set[int]] = defaultdict(set)
        self._rows: dict[int, list[Event]] = defaultdict(list)
        self._seen: set[tuple[str, str]] = set()
        self._fence: int | None = None

    def on_source_change(self, source_id: str, connected: bool) -> None:
        self._inbox.append((self._world.now_ms(), (source_id, connected)))

    def on_source_signal(self, signal: SourceSignal) -> None:
        self._inbox.append((self._world.now_ms(), signal))

    def on_event(self, event: Event) -> None:
        self._inbox.append((self._world.now_ms(), event))

    def _renew(self, source: str, at: int) -> _Lease:
        lease = self._members.get(source)
        if lease is None:
            lease = self._members[source] = _Lease(next(self._tokens), at)
        lease.heard_at = at
        return lease

    def _fold(self, at: int, item: tuple[str, bool] | SourceSignal | Event) -> None:
        if isinstance(item, tuple):
            source, connected = item
            if connected:
                self._renew(source, at)
            else:
                self._members.pop(source, None)
        elif isinstance(item, SourceSignal):
            if item.idle:
                self._members.pop(item.source_id, None)
            else:
                lease = self._renew(item.source_id, at)
                if item.progress_ms is not None:
                    cut = item.progress_ms // self._width * self._width
                    self._votes[cut].add(lease.token)
        else:
            self._renew(item.source_id, at)
            key = (item.source_id, item.event_id)
            if key in self._seen:
                return
            self._seen.add(key)
            end = (item.event_time_ms // self._width + 1) * self._width
            if self._fence is not None and end <= self._fence:
                self._world.emit_late_event(item)
            else:
                self._rows[end].append(item)

    def on_clock_tick(self, now_ms: int) -> None:
        inbox, self._inbox = self._inbox, []
        for at, item in inbox:
            self._fold(at, item)
        self._members = {source: lease for source, lease in self._members.items()
                         if now_ms - lease.heard_at < LEASE_MS}
        electorate = {lease.token for lease in self._members.values()}
        if not electorate:
            self._votes.clear()
            return

        # Sweep proposed barriers from newest to oldest. Votes for newer
        # barriers also certify older cuts. Compact away superseded ballots.
        covered = set()
        compact = defaultdict(set)
        certified = None
        for cut in sorted(self._votes, reverse=True):
            voters = (self._votes[cut] & electorate) - covered
            if voters:
                covered.update(voters)
                compact[cut] = voters
            if certified is None and covered == electorate:
                certified = cut
        self._votes = compact
        if certified is None or (self._fence is not None and certified <= self._fence):
            return
        self._fence = certified
        for end in sorted(end for end in self._rows if end <= certified):
            rows = self._rows.pop(end)
            self._world.emit_window_result(end - self._width, len(rows), sum(row.value for row in rows))
