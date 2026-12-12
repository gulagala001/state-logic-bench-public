"""Reconcile per-key journals on ticks; no generation or cancellation needed.

A purge replaces the key's journal. An origin callback must match the
unresolved launch in the current projection, so an abandoned callback has
nothing to resolve. Compact committed prefixes to bound replay work.
"""

from collections import defaultdict
from dataclasses import dataclass, field

from contract import OriginResponse, WorldBackend


@dataclass(frozen=True)
class _Read:
    request: str | None  # None is demand from an already-answered stale read


@dataclass(frozen=True)
class _Launch:
    attempt: str
    deadline: float


@dataclass(frozen=True)
class _Close:
    at: float
    response: OriginResponse | None


@dataclass
class _View:
    receipt: _Close | None = None
    launch: _Launch | None = None
    queued: list[str] = field(default_factory=list)
    refresh: bool = False
    retry_at: float = 0
    backoff: float = 0.75

    def body_at(self, now):
        if self.receipt is not None:
            r = self.receipt.response
            if now < self.receipt.at + r.fresh_s + r.grace_s:
                return r.body
        return None

    def needs_refresh(self, now):
        return self.receipt is None or now >= self.receipt.at + self.receipt.response.fresh_s


@dataclass
class _Journal:
    checkpoint: _View = field(default_factory=_View)
    events: list[_Read | _Launch | _Close] = field(default_factory=list)

    def replay(self):
        cp = self.checkpoint
        view = _View(cp.receipt, cp.launch, list(cp.queued), cp.refresh, cp.retry_at, cp.backoff)
        for event in self.events:
            if isinstance(event, _Read):
                if event.request is not None:
                    view.queued.append(event.request)
                elif view.launch is None:
                    view.refresh = True
            elif isinstance(event, _Launch):
                view.launch = event
                view.refresh = False
            else:
                view.launch = None
                view.queued.clear()
                view.refresh = False
                if event.response is not None:
                    view.receipt = event
                    view.retry_at = 0
                    view.backoff = 0.75
                else:
                    view.retry_at = event.at + view.backoff
                    view.backoff = min(12.0, view.backoff * 2)
        return view

    def record(self, fact):
        self.events.append(fact)
        if len(self.events) >= 32:
            self.checkpoint = self.replay()
            self.events.clear()


class EdgeCache:
    def __init__(self, world: WorldBackend) -> None:
        self.world = world
        self.logs = defaultdict(_Journal)
        self.routes = {}  # transport callback routing, not a cache entry index

    def _close(self, log, view, now, response):
        del self.routes[view.launch.attempt]
        log.record(_Close(now, response))
        body = response.body if response is not None else view.body_at(now)
        for request in view.queued:
            self.world.reply_client(request, body)

    def on_client_request(self, request_id: str, key: str) -> None:
        log = self.logs[key]
        view = log.replay()
        now = self.world.now()
        body = view.body_at(now)
        if body is not None:
            self.world.reply_client(request_id, body)
            if view.launch is None and view.needs_refresh(now) and now >= view.retry_at:
                log.record(_Read(None))
        else:
            # Queue through the cooldown; the next useful launch serves this batch.
            log.record(_Read(request_id))

    def on_origin_result(self, fetch_id: str, response: OriginResponse | None) -> None:
        key = self.routes.get(fetch_id)
        if key is None:
            return
        log = self.logs[key]
        view = log.replay()
        if view.launch is not None and view.launch.attempt == fetch_id:
            now = self.world.now()
            self._close(log, view, now, response if now < view.launch.deadline else None)

    def on_purge(self, key: str) -> None:
        log = self.logs.pop(key, None)
        if log is None:
            return
        view = log.replay()
        if view.launch is not None:
            del self.routes[view.launch.attempt]
        if view.queued:
            # Carry unanswered demand over, not the old attempt or cached body.
            self.logs[key].checkpoint.queued.extend(view.queued)

    def on_clock_tick(self, now_s: float) -> None:
        for key, log in self.logs.items():
            view = log.replay()
            if view.launch is not None:
                if now_s >= view.launch.deadline:
                    self._close(log, view, now_s, None)
            elif (view.queued or view.refresh) and now_s >= view.retry_at:
                fetch_id = self.world.start_origin_fetch(key)
                self.routes[fetch_id] = key
                log.record(_Launch(fetch_id, now_s + self.world.origin_timeout_s))
