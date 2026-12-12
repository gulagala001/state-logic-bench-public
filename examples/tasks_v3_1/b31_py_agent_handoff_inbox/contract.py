"""Workbench ports. Host calls are synchronous and serialized in arrival order."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Ask:
    key: str  # globally unique per request; a replay has exactly the same fields
    caller: str  # online at registration, not necessarily at replay
    worker: str


@dataclass(frozen=True)
class Reply:
    key: str
    text: str  # one immutable reply per request, possibly empty


@dataclass(frozen=True)
class Presence:
    agent: str
    online: bool  # current connectivity, not a toggle


@dataclass(frozen=True)
class Card:
    text: str | None  # None for a pending card or a takeover offer
    button: str | None  # opaque per-viewer control; None only for an owner awaiting a reply


class Workbench(Protocol):
    def __init__(self, parent: dict[str, str | None], saved: str | None = None):
        """Fixed forest. Each root (parent None) leads one team. All start online; leads stay online."""

    def receive(self, notice: Ask | Reply | Presence) -> None: ...

    def screen(self, viewer: str) -> dict[str, Card]:
        """Current cards keyed by request; empty for offline viewers."""

    def click(self, viewer: str, button: str) -> bool:
        """Apply this viewer's control, returning False with no effect if stale, foreign or unknown."""

    def report(self, lead: str) -> dict[str, str] | None:
        """Current complete team record keyed by request ({} if none), or None if not ready."""

    def save(self) -> str:
        """Sole checkpoint passed back as saved in a fresh process. No external storage."""
