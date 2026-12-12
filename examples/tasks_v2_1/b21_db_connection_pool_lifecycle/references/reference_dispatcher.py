"""Eager port-driven dispatcher: independent waiter and physical-operation ledgers."""

from dataclasses import dataclass

from contract import BackendResult, BorrowRequest, CancelWaiter, ReturnConnection, WorldBackend


@dataclass
class _Socket:
    borrower: str | None = None
    dirty: bool = False
    checked_through: int = -1
    checking: bool = False


class ConnectionPool:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world
        self._waiters: dict[str, tuple[int, float]] = {}
        self._sequence = 0
        self._sockets: dict[str, _Socket] = {}
        self._operations: dict[str, tuple[str, str | None, int]] = {}
        self._draining = False
        self._retry_at = 0.0

    def on_borrow(self, request: BorrowRequest) -> None:
        name = request.request_id
        if self._draining:
            self.world.reject_borrow(name, "draining")
            return
        self._sequence += 1
        self._waiters[name] = self._sequence, request.deadline_s
        self._dispatch()

    def on_cancel(self, cancelled: CancelWaiter) -> None:
        name = cancelled.request_id
        if self._waiters.pop(name, None) is not None:
            self.world.reject_borrow(name, "cancelled")
        self._dispatch()

    def on_return(self, returned: ReturnConnection) -> None:
        conn = returned.connection_id
        socket = self._sockets.get(conn)
        if socket is None or socket.borrower != returned.request_id:
            return
        if self._draining or returned.condition == "broken":
            self._close(conn)
        else:
            socket.borrower = None
            socket.dirty = returned.condition == "dirty"
            socket.checked_through = -1
        self._dispatch()

    def on_backend_result(self, result: BackendResult) -> None:
        operation = self._operations.pop(result.operation_id, None)
        if operation is None:
            return
        kind, conn, through = operation
        if kind == "connect":
            if result.ok:
                conn = result.connection_id
                if self._draining:
                    self.world.close_connection(conn)
                else:
                    self._sockets[conn] = _Socket(checked_through=through)
            else:
                self._retry_at = self.world.now() + 0.25
        elif conn in self._sockets:
            socket = self._sockets[conn]
            if result.ok:
                socket.checking = False
                socket.dirty = False
                socket.checked_through = through
            else:
                self._close(conn)
        self._dispatch()

    def on_drain(self) -> None:
        self._draining = True
        self._dispatch()

    def on_clock_tick(self, now_s: float) -> None:
        self._dispatch()

    def _close(self, conn: str) -> None:
        del self._sockets[conn]
        self.world.close_connection(conn)

    def _dispatch(self) -> None:
        if self._draining:
            for name in self._waiters:
                self.world.reject_borrow(name, "draining")
            self._waiters.clear()
            for conn, socket in list(self._sockets.items()):
                if socket.borrower is None:
                    self._close(conn)
            return

        now = self.world.now()
        for name, (_, deadline) in list(self._waiters.items()):
            if now >= deadline:
                del self._waiters[name]
                self.world.reject_borrow(name, "timeout")

        idle = {conn: socket for conn, socket in self._sockets.items()
                if socket.borrower is None and not socket.checking}
        while self._waiters:
            name = next(iter(self._waiters))
            sequence, _ = self._waiters[name]
            conn = next((c for c, s in idle.items() if s.checked_through >= sequence), None)
            if conn is None:
                break
            socket = idle.pop(conn)
            socket.borrower = name
            del self._waiters[name]
            self.world.grant_borrow(name, conn)

        opening = sum(kind == "connect" for kind, _, _ in self._operations.values())
        checking = sum(socket.checking for socket in self._sockets.values())
        needed = len(self._waiters) - opening - checking
        # Start maintenance alongside a slow open when it can service the head sooner.
        # Limit that work to actual backlog, preserving any checked socket for a grant.
        for conn, socket in list(idle.items())[:len(self._waiters)]:
            ticket = self.world.reset_connection(conn, validate_only=not socket.dirty)
            self._operations[ticket] = ("reset", conn, self._sequence)
            socket.checking = True
            needed -= 1
        while needed > 0 and now >= self._retry_at:
            if len(self._sockets) + opening >= self.world.max_connections:
                break
            ticket = self.world.open_connection()
            self._operations[ticket] = ("connect", None, self._sequence)
            opening += 1
            needed -= 1
