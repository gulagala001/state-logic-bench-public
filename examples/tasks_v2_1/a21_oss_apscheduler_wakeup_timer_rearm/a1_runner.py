"""Run the private as-is probes with the pinned checkout's src/ on PYTHONPATH."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import apscheduler
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.schedulers.base import STATE_PAUSED, STATE_RUNNING, STATE_STOPPED
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

UTC = timezone.utc
EPOCH = datetime(2040, 1, 1, tzinfo=UTC)
RETRY = 5
PERIOD = 10


class ProbeLoop(asyncio.SelectorEventLoop):
    """Keep real asyncio callback scheduling, but advance time without sleeps."""

    now = 1000

    def time(self):
        return self.now


class SchedulerClock(datetime):
    @classmethod
    def now(cls, tz=None):
        instant = EPOCH + timedelta(seconds=asyncio.get_running_loop().time())
        return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)


class StoreError(RuntimeError):
    pass


class ProbeStore(MemoryJobStore):
    operation: str | None = None
    remaining = 0

    def __init__(self):
        super().__init__()
        self.faults = []
        self.scans = 0

    def inject(self, operation):
        if self.operation == operation and self.remaining:
            self.remaining -= 1
            self.faults.append(operation)
            raise StoreError(operation)

    def get_due_jobs(self, now):
        self.scans += 1
        self.inject("lookup")
        return super().get_due_jobs(now)

    def update_job(self, job):
        super().update_job(job)
        self.inject("update")

    def get_next_run_time(self):
        self.inject("next_run")
        return super().get_next_run_time()

    def remove_job(self, job_id):
        super().remove_job(job_id)
        self.inject("removal")


async def settle():
    # A delayed callback enqueues a wakeup, which can then submit a coroutine
    # job; yield enough loop turns for all of that and its completion callback.
    for _ in range(6):
        await asyncio.sleep(0)


async def advance(seconds):
    asyncio.get_running_loop().now += seconds
    await settle()


class Probe:
    def __init__(self):
        self.store = ProbeStore()
        self.scheduler = AsyncIOScheduler(
            jobstores={"default": self.store}, timezone=UTC,
            jobstore_retry_interval=RETRY, job_defaults={"misfire_grace_time": None},
        )
        self.runs = []
        self.callback_errors = []

    @property
    def timer(self):
        return self.scheduler._timeout

    def armed(self):
        return self.timer is not None and not self.timer.cancelled()

    async def record(self, name):
        self.runs.append(name)

    def date(self, name, offset):
        instant = SchedulerClock.now(UTC) + timedelta(seconds=offset)
        self.scheduler.add_job(self.record, DateTrigger(instant, UTC), args=(name,))

    def recurring(self):
        instant = SchedulerClock.now(UTC)
        self.scheduler.add_job(
            self.record, IntervalTrigger(seconds=PERIOD, start_date=instant, timezone=UTC),
            next_run_time=instant, args=("recurring",),
        )

    def fail(self, operation, count=1):
        self.store.operation = operation
        self.store.remaining = count


@asynccontextmanager
async def probe():
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    p = Probe()
    loop.set_exception_handler(lambda _loop, context: p.callback_errors.append(context))
    try:
        yield p
    finally:
        if p.scheduler.running:
            p.scheduler.shutdown()
        await settle()
        loop.set_exception_handler(previous)


async def future_job():
    async with probe() as p:
        p.date("future", 100)
        p.scheduler.start()
        await settle()
        assert p.scheduler.state == STATE_RUNNING and p.armed() and not p.runs
        assert not p.callback_errors
        return "RUNNING_ARMED"


async def last_job():
    async with probe() as p:
        p.date("last", -1)
        p.scheduler.start()
        await settle()
        assert p.scheduler.state == STATE_RUNNING and p.timer is None
        assert p.runs == ["last"] and not p.scheduler.get_jobs()
        p.date("new", -1)
        await settle()
        assert p.runs == ["last", "new"] and not p.callback_errors
        return "LAST_JOB_RAN_IDLE_ADD_RAN"


async def pause_at_deadline():
    async with probe() as p:
        p.date("near", 10)
        p.date("far", 100)
        p.scheduler.start()
        await settle()
        assert p.armed()
        p.scheduler.pause()
        assert p.armed()  # The outstanding callback hasn't noticed the pause yet.
        await advance(10)
        assert p.scheduler.state == STATE_PAUSED and p.timer is None and not p.runs
        assert p.store.scans == 1
        p.scheduler.resume()
        await settle()
        assert p.scheduler.state == STATE_RUNNING and p.armed()
        assert p.runs == ["near"] and not p.callback_errors
        return "PAUSE_RETAINS_CALLBACK_THEN_DRAINS"


async def due_lookup_error():
    async with probe() as p:
        p.date("due", -1)
        p.fail("lookup")
        p.scheduler.start(paused=True)
        await settle()
        assert p.scheduler.state == STATE_PAUSED and p.store.scans == 0
        p.scheduler.resume()
        await settle()
        assert p.store.faults == ["lookup"] and p.armed() and not p.runs
        await advance(RETRY)
        assert p.runs == ["due"] and not p.callback_errors
        return "LOOKUP_RETRIED_AND_JOB_RAN"


async def periodic_failure(operation, count=1):
    async with probe() as p:
        p.recurring()
        if operation == "removal":
            p.date("one-shot", PERIOD + 2)
        p.scheduler.start()
        await settle()
        assert p.runs == ["recurring"] and p.armed()

        p.fail(operation, count)
        await advance(PERIOD)  # Failure on an autonomous, timer-driven pass.
        assert p.runs.count("recurring") == 2
        if operation == "removal":
            assert not p.store.faults
            await advance(2)
            assert p.runs.count("one-shot") == 1
        assert p.store.faults == [operation]

        before = p.runs.count("recurring")
        scans = p.store.scans
        await advance(RETRY - 1)
        assert p.store.scans == scans
        await advance(1)
        await advance(RETRY)
        await advance(PERIOD)
        if p.callback_errors:
            assert len(p.callback_errors) == 1
            assert isinstance(p.callback_errors[0].get("exception"), StoreError)
            assert p.store.faults == [operation] and p.store.scans == scans
            assert p.scheduler.state == STATE_RUNNING and p.timer is None
            assert p.runs.count("recurring") == before
            return "CALLBACK_ERROR_AND_STRANDED"

        assert p.store.faults == [operation] * count
        assert p.runs.count("recurring") > before and p.armed()
        assert p.scheduler.state == STATE_RUNNING
        return "TWO_FAILURES_RETRIED_AND_JOB_RAN" if count == 2 else "RETRIED_AND_JOB_RAN"


async def add_after_error():
    async with probe() as p:
        p.date("original", 100)
        p.fail("next_run")
        p.scheduler.start()
        await settle()
        assert p.store.faults == ["next_run"] and p.store.scans == 1 and not p.runs
        p.date("new", -1)  # No clock advance and hence no delayed retry yet.
        await settle()
        assert p.runs == ["new"] and p.armed() and p.scheduler.state == STATE_RUNNING
        return "ADDED_JOB_RAN_AND_ARMED"


async def shutdown_while_armed():
    async with probe() as p:
        p.date("future", 100)
        p.scheduler.start()
        await settle()
        assert p.armed()
        timer = p.timer
        p.scheduler.shutdown()
        await settle()
        await advance(100)
        assert p.scheduler.state == STATE_STOPPED and p.timer is None and timer.cancelled()
        assert not p.runs and not p.callback_errors
        return "STOPPED_AND_TIMER_CANCELLED"


async def main():
    print(json.dumps({
        "future_job": await future_job(),
        "last_job": await last_job(),
        "pause_at_deadline": await pause_at_deadline(),
        "due_lookup_error": await due_lookup_error(),
        "update_ack_error": await periodic_failure("update"),
        "next_run_query_error": await periodic_failure("next_run"),
        "removal_ack_error": await periodic_failure("removal"),
        "two_next_run_errors": await periodic_failure("next_run", count=2),
        "add_after_error": await add_after_error(),
        "shutdown_while_armed": await shutdown_while_armed(),
    }))


if __name__ == "__main__":
    assert Path(apscheduler.__file__).resolve().is_relative_to(Path.cwd() / "src")
    # Only the scheduler's wall-clock reads need to track the loop's virtual
    # monotonic time. Jobs opt out of misfire checks against real wall time.
    with patch("apscheduler.schedulers.base.datetime", SchedulerClock):
        with asyncio.Runner(loop_factory=ProbeLoop) as runner:
            runner.run(main())
