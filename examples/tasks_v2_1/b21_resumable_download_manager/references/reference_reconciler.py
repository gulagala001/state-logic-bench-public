"""Private reference: ticks reconcile physical leases against a fresh desired allocation."""

from dataclasses import dataclass

from contract import EnvironmentEvent, TransferEvent, UserCommand, WorldBackend


@dataclass
class _Intent:
    size: int
    urgent: bool
    ranges: bool
    hold: bool = False


class DownloadManager:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world
        self.requests = set()
        self.wanted = {}
        self.outcomes = {"completed": set(), "failed": set(), "cancelled": set()}
        self.leases = {}  # file -> stream
        self.durable = {}
        self.online = True

    def _forget_partial(self, name):
        self.world.discard_partial(name)
        self.durable.pop(name, None)

    def _release(self, name, *, already_closed=False):
        lease = self.leases.pop(name, None)
        if lease is not None and not already_closed:
            self.world.stop_stream(lease)
        if not self.wanted[name].ranges and self.durable.get(name):
            self._forget_partial(name)

    def _retire(self, name, outcome):
        if outcome != "completed":
            self._forget_partial(name)
        del self.wanted[name]
        self.outcomes[outcome].add(name)

    def on_user_command(self, cmd: UserCommand) -> None:
        if cmd.cmd_id in self.requests:
            return
        self.requests.add(cmd.cmd_id)
        name = cmd.download_id
        if cmd.kind == "enqueue":
            if name not in self.wanted and not any(name in done for done in self.outcomes.values()):
                self.wanted[name] = _Intent(cmd.total_bytes, cmd.priority == "high", cmd.resumable)
        elif name in self.wanted:
            if cmd.kind == "pause":
                self.wanted[name].hold = True
                self._release(name)
            elif cmd.kind == "resume":
                self.wanted[name].hold = False
            elif cmd.kind == "cancel":
                lease = self.leases.pop(name, None)
                if lease is not None:
                    self.world.stop_stream(lease)
                self._retire(name, "cancelled")

    def on_transfer_event(self, event: TransferEvent) -> None:
        name = next((n for n, s in self.leases.items() if s == event.stream_id), None)
        if name is None:
            return
        if event.kind == "chunk":
            offset = self.durable.get(name, 0)
            if event.offset == offset and 0 < event.bytes_received <= self.wanted[name].size - offset:
                self.durable[name] = offset + event.bytes_received
        elif event.kind in ("completed", "error"):
            if event.kind == "completed":
                del self.leases[name]
                self._retire(name, "completed")
            elif event.permanent:
                del self.leases[name]
                self._retire(name, "failed")
            else:
                self._release(name, already_closed=True)

    def on_environment_event(self, event: EnvironmentEvent) -> None:
        if event.network_online is not None:
            self.online = event.network_online
            if not self.online:
                for name in list(self.leases):
                    self._release(name)

    def _target(self):
        if not self.online:
            return []
        # The fixed floor is the retained partials. Withdrawing a
        # non-resumable lease removes its partial, so pack its full size.
        partials = sum(self.durable.get(n, 0) for n, intent in self.wanted.items() if intent.ranges)
        remaining = self.world.available_disk_bytes - partials
        eligible = [n for n, intent in self.wanted.items() if not intent.hold]
        eligible.sort(key=lambda n: (not self.wanted[n].urgent, n not in self.leases))
        desired = []
        for n in eligible:
            if len(desired) >= self.world.max_concurrent_streams:
                break
            intent = self.wanted[n]
            cost = intent.size - (self.durable.get(n, 0) if intent.ranges else 0)
            if cost <= remaining:
                desired.append(n)
                remaining -= cost
        return desired

    def on_clock_tick(self, now_s: float) -> None:
        desired = self._target()
        for name in sorted(self.leases.keys() - set(desired)):
            self._release(name)
        for name in desired:
            if name not in self.leases:
                self.leases[name] = self.world.start_stream(name, self.durable.get(name, 0))
        paused = {name for name, intent in self.wanted.items() if intent.hold}
        self.world.emit_status(
            active=set(self.leases), paused=paused, queued=self.wanted.keys() - self.leases.keys() - paused,
            **self.outcomes, progress_bytes=dict(self.durable),
            reserved_bytes=sum(self.wanted[n].size if n in self.leases else self.durable.get(n, 0)
                               for n in self.wanted),
        )
