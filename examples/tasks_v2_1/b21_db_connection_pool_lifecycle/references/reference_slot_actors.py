"""Tick-driven broker over fixed slot actors; no dynamic capacity reservations."""

from collections import deque
from dataclasses import dataclass

from contract import BackendResult, BorrowRequest, CancelWaiter, ReturnConnection, WorldBackend


@dataclass
class _Slot:
    world: WorldBackend
    connection: str | None = None
    operation: str | None = None
    lease: str | None = None
    rollback_required: bool = False
    verified_at: int = -1
    cooldown_until: float = 0.0

    def start(self, revision: int) -> None:
        self.verified_at = revision
        if self.connection is None:
            self.operation = self.world.open_connection()
        else:
            self.operation = self.world.reset_connection(
                self.connection, validate_only=not self.rollback_required
            )

    def ready_for(self, revision: int) -> bool:
        return (self.connection is not None and self.operation is None and self.lease is None
                and not self.rollback_required and self.verified_at >= revision)

    def release(self, returned: ReturnConnection, draining: bool) -> None:
        if returned.request_id != self.lease:
            return
        self.lease = None
        self.verified_at = -1
        if draining or returned.condition == "broken":
            self.close()
        else:
            self.rollback_required = returned.condition == "dirty"

    def finish(self, result: BackendResult, draining: bool) -> None:
        self.operation = None
        if not result.ok:
            self.close()
            self.cooldown_until = self.world.now() + 0.5
            return
        self.connection = result.connection_id
        self.rollback_required = False
        if draining:
            self.close()

    def close(self) -> None:
        if self.connection is not None:
            self.world.close_connection(self.connection)
            self.connection = None
            self.operation = None  # A retired socket's late reports no longer address this actor.
        self.verified_at = -1
        self.rollback_required = False


class ConnectionPool:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world
        self._slots = [_Slot(world) for _ in range(world.max_connections)]
        self._requests = deque()
        self._withdrawn = set()
        self._revision = 0
        self._draining = False

    def on_borrow(self, request: BorrowRequest) -> None:
        if self._draining:
            self.world.reject_borrow(request.request_id, "draining")
        elif self.world.now() >= request.deadline_s:
            self.world.reject_borrow(request.request_id, "timeout")
        else:
            self._revision += 1
            self._requests.append((self._revision, request))

    def on_cancel(self, cancelled: CancelWaiter) -> None:
        if not self._draining:
            self._withdrawn.add(cancelled.request_id)

    def on_return(self, returned: ReturnConnection) -> None:
        for slot in self._slots:
            if returned.connection_id == slot.connection:
                slot.release(returned, self._draining)
                break

    def on_backend_result(self, result: BackendResult) -> None:
        for slot in self._slots:
            if result.operation_id == slot.operation:
                slot.finish(result, self._draining)
                break

    def on_drain(self) -> None:
        self._draining = True
        for slot in self._slots:
            if slot.lease is None:
                slot.close()  # Unresolved opens have no socket and must still report.

    def on_clock_tick(self, now_s: float) -> None:
        survivors = deque()
        for revision, request in self._requests:
            name = request.request_id
            if name in self._withdrawn:
                self.world.reject_borrow(name, "cancelled")
            elif self._draining:
                self.world.reject_borrow(name, "draining")
            elif now_s >= request.deadline_s:
                self.world.reject_borrow(name, "timeout")
            else:
                survivors.append((revision, request))
        self._requests = survivors
        self._withdrawn.clear()
        if self._draining:
            return

        while survivors:
            revision, request = survivors[0]
            slot = next((slot for slot in self._slots if slot.ready_for(revision)), None)
            if slot is None:
                break
            survivors.popleft()
            slot.lease = request.request_id
            self.world.grant_borrow(slot.lease, slot.connection)

        # An idle socket may be faster than a concurrent connect. Wake idle
        # actors first; use dormant actors only for the remaining shortfall.
        idle = [s for s in self._slots if s.connection is not None and
                s.lease is None and s.operation is None and now_s >= s.cooldown_until]
        for slot in idle[:len(survivors)]:
            slot.start(self._revision)
        shortfall = len(survivors) - sum(s.operation is not None for s in self._slots)
        empty = [s for s in self._slots if s.connection is None and
                 s.operation is None and now_s >= s.cooldown_until]
        for slot in empty[:max(0, shortfall)]:
            slot.start(self._revision)
