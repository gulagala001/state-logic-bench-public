"""Implement the collaborative notebook described in prompt.md."""

from contract import ClientConnectivity, NetworkPacket, UserAction, WorldBackend


class CollabSyncSystem:
    def __init__(self, world: WorldBackend, client_id: str, client_ids: tuple[str, ...]) -> None:
        self.world = world
        self.client_id = client_id
        self.client_ids = client_ids

    def on_user_action(self, action: UserAction) -> None:
        raise NotImplementedError

    def on_network_packet(self, packet: NetworkPacket) -> None:
        raise NotImplementedError

    def on_connectivity_change(self, event: ClientConnectivity) -> None:
        raise NotImplementedError

    def on_clock_tick(self, now_s: float) -> None:
        raise NotImplementedError
