"""Both response-triggered work and autonomous retries use the same claim path."""

import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock, Thread

from executor import ExecutorClient, ExecutorUnavailable
from store import Store


log = logging.getLogger(__name__)


class Dispatcher:
    workers = 6
    sweep_interval = 0.05
    lease_seconds = 1.2

    def __init__(self, store: Store, executor: ExecutorClient) -> None:
        self._store = store
        self._executor = executor
        self._pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="dispatch")
        self._stopping = Event()
        self._lock = Lock()
        # Bound local work, and don't start a second local task for a worker that
        # was paused beyond its lease. SQLite claims are the durable coordination.
        self._active: set[str] = set()
        self._sweeper = Thread(target=self._sweep, name="approval-retry")

    def start(self) -> None:
        self._sweeper.start()

    def close(self) -> None:
        with self._lock:
            self._stopping.set()
        self._sweeper.join()
        self._pool.shutdown(wait=True)

    def offer(self, call_id: str) -> None:
        with self._lock:
            if self._stopping.is_set() or call_id in self._active:
                return
            if len(self._active) >= self.workers:
                return   # The sweeper will pick up work that didn't fit.
            self._active.add(call_id)
            try:
                self._pool.submit(self._dispatch, call_id)
            except Exception:
                self._active.discard(call_id)
                log.exception("Could not schedule execution for %s", call_id)

    def _sweep(self) -> None:
        while not self._stopping.is_set():
            try:
                for call_id in self._store.due(self.workers * 2):
                    self.offer(call_id)
            except Exception:
                log.exception("Could not scan for approved calls")
            self._stopping.wait(self.sweep_interval)

    def _dispatch(self, call_id: str) -> None:
        try:
            claim = self._store.claim(call_id, self.lease_seconds)
            if claim is None:
                return
            try:
                # Only a successful lookup that explicitly says "missing" can
                # authorize a replay. An error leaves the call approved for retry.
                execution_id = self._executor.lookup(call_id) if claim.attempt > 1 else None
                if execution_id is None:
                    execution_id = self._executor.execute(call_id, claim.tool, claim.arguments_json)
                self._store.finish(claim, execution_id)
            except Exception as exc:
                if isinstance(exc, ExecutorUnavailable):
                    log.debug("Executor unconfirmed for %s: %s", call_id, exc)
                else:
                    log.exception("Could not settle execution for %s", call_id)
                delay = 0.1 * 2 ** min(claim.attempt - 1, 3)
                self._store.defer(claim, delay)
        except Exception:
            # A claim that couldn't be released becomes retryable by lease expiry.
            log.exception("Could not process claim for %s", call_id)
        finally:
            with self._lock:
                self._active.discard(call_id)
