"""Private reference: callbacks feed ready lanes and a timer-ordered retry queue."""

from collections import deque
from dataclasses import dataclass
from heapq import heappop, heappush

from contract import EnvironmentEvent, TransferEvent, UserCommand, WorldBackend


@dataclass
class _Job:
    size: int
    priority: str
    resumable: bool
    progress: int = 0
    stream: str | None = None
    held: bool = False
    outcome: str | None = None
    ticket: int = 0
    failures: int = 0


class DownloadManager:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world
        self.jobs = {}
        self.request_ids = set()
        self.streams = {}
        self.ready = {p: deque() for p in ("high", "normal")}
        self.retries = []
        self.online = True
        self.sequence = 0

    def _queue(self, download_id, delay=0):
        job = self.jobs[download_id]
        self.sequence += 1
        job.ticket = self.sequence
        if delay:
            heappush(self.retries, (self.world.now() + delay, job.ticket, download_id))
        else:
            self.ready[job.priority].append((job.ticket, download_id))

    def _discard(self, download_id):
        self.world.discard_partial(download_id)
        self.jobs[download_id].progress = 0

    def _detach(self, job, *, stop):
        if job.stream is not None:
            if stop:
                self.world.stop_stream(job.stream)
            self.streams.pop(job.stream)
            job.stream = None

    def _interrupt(self, download_id):
        job = self.jobs[download_id]
        self._detach(job, stop=True)
        if not job.resumable and job.progress:
            self._discard(download_id)
        if not job.held:
            self._queue(download_id)

    def on_user_command(self, cmd: UserCommand) -> None:
        if cmd.cmd_id in self.request_ids:
            return
        self.request_ids.add(cmd.cmd_id)
        name = cmd.download_id
        job = self.jobs.get(name)
        if cmd.kind == "enqueue" and job is None:
            self.jobs[name] = _Job(cmd.total_bytes, cmd.priority, cmd.resumable)
            self._queue(name)
        elif job is not None and job.outcome is None:
            if cmd.kind == "pause" and not job.held:
                job.held = True
                job.ticket = 0
                self._interrupt(name)
            elif cmd.kind == "resume" and job.held:
                job.held = False
                self._queue(name)
            elif cmd.kind == "cancel":
                self._detach(job, stop=True)
                self._discard(name)
                job.outcome = "cancelled"
        self._schedule()

    def on_transfer_event(self, event: TransferEvent) -> None:
        name = self.streams.get(event.stream_id)
        if name is None:
            return
        job = self.jobs[name]
        if event.kind == "chunk" and event.offset == job.progress:
            if 0 < event.bytes_received <= job.size - job.progress:
                job.progress += event.bytes_received
                job.failures = 0
        elif event.kind == "completed":
            self._detach(job, stop=False)
            job.outcome = "completed"
        elif event.kind == "error":
            self._detach(job, stop=False)
            if event.permanent:
                self._discard(name)
                job.outcome = "failed"
            else:
                if not job.resumable and job.progress:
                    self._discard(name)
                job.failures += 1
                self._queue(name, delay=0.5 * 2 ** min(job.failures - 1, 5))
        self._schedule()

    def on_environment_event(self, event: EnvironmentEvent) -> None:
        if event.network_online is not None:
            self.online = event.network_online
        self._schedule()

    def on_clock_tick(self, now_s: float) -> None:
        self._schedule()

    def _committed(self):
        return sum(j.size if j.stream is not None else j.progress
                   for j in self.jobs.values() if j.outcome is None)

    def _uncommit(self, name):
        """Space recovered by interrupting this particular stream."""
        job = self.jobs[name]
        return job.size - job.progress if job.resumable else job.size

    def _release_pressure(self):
        names = sorted(self.streams.values(),
                       key=lambda d: (self.jobs[d].priority == "high", -self._uncommit(d)))
        for d in names:
            if self.online and self._committed() <= self.world.available_disk_bytes:
                break
            self._interrupt(d)

    def _make_room(self, name):
        job = self.jobs[name]
        missing = self._committed() + job.size - job.progress - self.world.available_disk_bytes
        slot_needed = len(self.streams) >= self.world.max_concurrent_streams
        if missing <= 0 and not slot_needed:
            return True
        if job.priority != "high":
            return False
        normals = [d for d in self.streams.values() if self.jobs[d].priority == "normal"]
        normals.sort(key=self._uncommit, reverse=True)
        # Plan the whole displacement before touching a healthy stream.
        victims = []
        for d in normals:
            victims.append(d)
            missing -= self._uncommit(d)
            if missing <= 0:
                for victim in victims:
                    self._interrupt(victim)
                return True
        return False

    def _schedule(self):
        while self.retries and self.retries[0][0] <= self.world.now():
            _, ticket, d = heappop(self.retries)
            if ticket == self.jobs[d].ticket:
                self.ready[self.jobs[d].priority].append((ticket, d))
        self._release_pressure()
        if self.online:
            for lane in self.ready.values():
                for _ in range(len(lane)):
                    ticket, d = lane.popleft()
                    j = self.jobs[d]
                    if ticket != j.ticket or j.held or j.stream or j.outcome:
                        continue
                    if self._make_room(d):
                        j.stream = self.world.start_stream(d, j.progress)
                        self.streams[j.stream] = d
                    else:
                        lane.append((ticket, d))
        self._publish()

    def _publish(self):
        buckets = {s: [] for s in ("active", "paused", "queued", "completed", "failed", "cancelled")}
        for name, job in self.jobs.items():
            state = job.outcome or ("active" if job.stream is not None else "paused" if job.held else "queued")
            buckets[state].append(name)
        self.world.emit_status(**buckets, progress_bytes={d: j.progress for d, j in self.jobs.items() if j.progress},
                               reserved_bytes=self._committed())
