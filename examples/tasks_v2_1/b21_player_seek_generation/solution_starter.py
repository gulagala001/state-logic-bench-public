"""Implement the player controller. Choose your own internal representation."""

from contract import End, Frame, PlaybackPorts, Seek


class PlaybackController:
    def __init__(self, ports: PlaybackPorts) -> None:
        self.ports = ports

    def on_event(self, event: Seek | Frame | End) -> None:
        raise NotImplementedError
