"""Public adapter between seek UI, asynchronous decoder, and the display."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Seek:
    position_ms: int


@dataclass(frozen=True)
class Frame:
    handle: str
    frame_id: str
    position_ms: int


@dataclass(frozen=True)
class End:
    handle: str


class PlaybackPorts(Protocol):
    def request_decode(self, position_ms: int) -> str:
        """Start decoding and return a fresh opaque handle."""
        ...

    def display(self, frame: Frame) -> None:
        """Show the decoded frame on the viewer's display."""
        ...

    def playback_ended(self) -> None:
        """Tell the viewer that their chosen playback has ended."""
        ...
