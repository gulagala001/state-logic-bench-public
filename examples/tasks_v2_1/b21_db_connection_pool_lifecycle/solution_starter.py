"""Design the pool mechanism described in prompt.md."""

from contract import BackendResult, BorrowRequest, CancelWaiter, ReturnConnection, WorldBackend


class ConnectionPool:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world

    def on_borrow(self, request: BorrowRequest) -> None:
        raise NotImplementedError

    def on_return(self, returned: ReturnConnection) -> None:
        raise NotImplementedError

    def on_cancel(self, cancelled: CancelWaiter) -> None:
        raise NotImplementedError

    def on_backend_result(self, result: BackendResult) -> None:
        raise NotImplementedError

    def on_drain(self) -> None:
        raise NotImplementedError

    def on_clock_tick(self, now_s: float) -> None:
        raise NotImplementedError
