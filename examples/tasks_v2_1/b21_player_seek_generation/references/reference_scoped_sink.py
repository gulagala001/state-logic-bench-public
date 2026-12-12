"""Independent reference: attach a dispatch sink only to the live decode."""

from contract import End, Frame, Seek


class PlaybackController:
    def __init__(self, ports):
        self.ports = ports
        self._sinks = {}

    def on_event(self, event):
        if isinstance(event, Seek):
            self._sinks = {self.ports.request_decode(event.position_ms): self._deliver}
        else:
            sink = self._sinks.get(event.handle)
            if sink is not None:
                sink(event)

    def _deliver(self, event):
        if isinstance(event, Frame):
            self.ports.display(event)
        elif isinstance(event, End):
            self._sinks.pop(event.handle)
            self.ports.playback_ended()
