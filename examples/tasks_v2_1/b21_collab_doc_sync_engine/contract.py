"""External inputs, transport, and the document actually displayed at a client."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class UserEdit:
    """Replace the text of a named section (create it if absent)."""

    time_s: float
    client_id: str
    op_id: str
    section: str
    text: str


@dataclass(frozen=True)
class UserUndo:
    time_s: float
    client_id: str
    op_id: str


@dataclass(frozen=True)
class UserRedo:
    time_s: float
    client_id: str
    op_id: str


UserAction = UserEdit | UserUndo | UserRedo


@dataclass(frozen=True)
class ClientConnectivity:
    client_id: str
    online: bool


@dataclass(frozen=True)
class NetworkPacket:
    """Delivery at target_client. Payload contents belong to the sender's design."""

    time_s: float
    target_client: str
    payload: dict


WorldEvent = UserAction | ClientConnectivity | NetworkPacket


class WorldBackend(Protocol):
    def now(self) -> float: ...

    def send_packet(self, target_client: str, payload: dict) -> None: ...

    def publish_client_view(self, client_id: str, sections: dict[str, str], *,
                            revision: int | str | None = None, synced: bool = True) -> None: ...


class CollabSyncSystem(Protocol):
    def on_user_action(self, action: UserAction) -> None: ...

    def on_network_packet(self, packet: NetworkPacket) -> None: ...

    def on_connectivity_change(self, event: ClientConnectivity) -> None: ...

    def on_clock_tick(self, now_s: float) -> None: ...
