"""Author reference: active playback identity with a terminal flag."""

from contract import End, Frame, Seek


class PlaybackController:
    def __init__(self, ports):
        self.ports = ports
        self.selected = None
        self.finished = True

    def on_event(self, event):
        if isinstance(event, Seek):
            self.selected = self.ports.request_decode(event.position_ms)
            self.finished = False
        elif event.handle == self.selected and not self.finished:
            if isinstance(event, Frame):
                self.ports.display(event)
            elif isinstance(event, End):
                self.finished = True
                self.ports.playback_ended()
