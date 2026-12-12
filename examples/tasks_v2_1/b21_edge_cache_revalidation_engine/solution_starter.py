"""Design the CDN edge mechanism described in prompt.md."""

from contract import OriginResponse, WorldBackend


class EdgeCache:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world

    def on_client_request(self, request_id: str, key: str) -> None:
        raise NotImplementedError

    def on_origin_result(self, fetch_id: str, response: OriginResponse | None) -> None:
        raise NotImplementedError

    def on_purge(self, key: str) -> None:
        raise NotImplementedError

    def on_clock_tick(self, now_s: float) -> None:
        raise NotImplementedError
