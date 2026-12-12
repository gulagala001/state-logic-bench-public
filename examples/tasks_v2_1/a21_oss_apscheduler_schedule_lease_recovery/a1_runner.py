"""Private A1 probes. Run from an APScheduler checkout with its src/ on PYTHONPATH."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from operator import add
from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
from apscheduler import (
    AsyncScheduler,
    ConflictPolicy,
    Job,
    JobOutcome,
    JobReleased,
    Schedule,
    ScheduleUpdated,
    Task,
)
from apscheduler.abc import DataStore
from apscheduler.datastores.memory import MemoryDataStore
from apscheduler.datastores.sqlalchemy import SQLAlchemyDataStore
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

DUE = datetime(2000, 1, 1, 12, tzinfo=timezone.utc)
LATER = datetime(2099, 1, 1, 12, tzinfo=timezone.utc)
LIVE = timedelta(hours=1)
EXPIRED = -LIVE
DEAD = "old-scheduler"
REPLACEMENT = "replacement"
TASK_ID = "example-task"


def sqlite(path: Path) -> SQLAlchemyDataStore:
    return SQLAlchemyDataStore(f"sqlite:///{path}")


@asynccontextmanager
async def started(store: DataStore) -> AsyncIterator[AsyncScheduler]:
    # Entering the scheduler context initializes the public datastore and broker
    # services without starting either of the processing loops.
    async with AsyncScheduler(data_store=store, cleanup_interval=None) as scheduler:
        yield scheduler


async def add_task(store: DataStore) -> None:
    await store.add_task(Task(id=TASK_ID, func=None, job_executor="async"))


async def add_schedule(
    store: DataStore,
    *,
    schedule_id: str = "schedule",
    fire_time: datetime | None = DUE,
    paused: bool = False,
) -> None:
    trigger = DateTrigger(fire_time or DUE)
    trigger.next()
    await store.add_schedule(
        Schedule(
            id=schedule_id,
            task_id=TASK_ID,
            trigger=trigger,
            job_executor="async",
            next_fire_time=fire_time,
            paused=paused,
        ),
        ConflictPolicy.exception,
    )


async def orphan(store: DataStore, duration: timedelta) -> None:
    await add_task(store)
    await add_schedule(store)
    assert [s.id for s in await store.acquire_schedules(DEAD, duration, 1)] == ["schedule"]


async def lease_state(store: DataStore, *, expired: bool) -> str:
    (schedule,) = await store.get_schedules()
    if schedule.acquired_by is None and schedule.acquired_until is None and expired:
        return "LEASE_CLEARED"
    assert schedule.acquired_by == DEAD and schedule.acquired_until is not None
    assert (schedule.acquired_until < datetime.now(timezone.utc)) == expired
    return "EXPIRED_LEASE_RETAINED" if expired else "ACTIVE_LEASE_RETAINED"


async def memory_expired_lease() -> str:
    async with started(store := MemoryDataStore()):
        await orphan(store, EXPIRED)
        await store.cleanup()
        return await lease_state(store, expired=True)


async def sqlite_expired_lease(path: Path) -> str:
    async with started(old := sqlite(path)):
        await orphan(old, EXPIRED)
    async with started(new := sqlite(path)):
        await new.cleanup()
        return await lease_state(new, expired=True)


async def sqlite_next_run_after_crash(path: Path) -> str:
    async with started(old := sqlite(path)):
        await orphan(old, EXPIRED)
        await add_schedule(old, schedule_id="daily", fire_time=LATER)
    async with started(new := sqlite(path)):
        await new.cleanup()
        next_run = await new.get_next_schedule_run_time()
        if next_run == DUE:
            return "ORPHAN_IS_NEXT"
        assert next_run == LATER
        return "LATER_SCHEDULE_IS_NEXT"


async def memory_recovery_notification() -> str:
    async with started(store := MemoryDataStore()) as scheduler:
        await orphan(store, EXPIRED)
        # Drain LocalEventBroker delivery on context exit. Publishing dispatches
        # subscribers in its task group, so an immediate empty list is not proof.
        updates: list[ScheduleUpdated] = []
        scheduler.subscribe(updates.append, ScheduleUpdated, is_async=True)
        await store.cleanup()

    if not updates:
        return "NO_SCHEDULE_UPDATE"
    (event,) = updates
    assert (event.schedule_id, event.task_id, event.next_fire_time) == ("schedule", TASK_ID, DUE)
    return "SCHEDULE_UPDATE_PUBLISHED"


async def sqlite_live_lease(path: Path) -> str:
    async with started(store := sqlite(path)):
        await orphan(store, LIVE)
        (before,) = await store.get_schedules()
        await store.cleanup()
        (after,) = await store.get_schedules()
        assert after.acquired_until == before.acquired_until
        assert not await store.acquire_schedules(REPLACEMENT, LIVE, 1)
        return await lease_state(store, expired=False)


async def memory_expired_job() -> str:
    async with started(store := MemoryDataStore()):
        await add_task(store)
        job = Job(task_id=TASK_ID, executor="async", result_expiration_time=LIVE)
        await store.add_job(job)
        assert [j.id for j in await store.acquire_jobs(DEAD, EXPIRED, 1)] == [job.id]
        await store.cleanup()
        assert not await store.get_jobs([job.id])
        result = await store.get_job_result(job.id)
        assert result is not None and result.outcome is JobOutcome.abandoned
        return "ABANDONED_JOB_RELEASED"


async def sqlite_finished_without_jobs(path: Path) -> str:
    async with started(store := sqlite(path)):
        await add_task(store)
        await add_schedule(store, fire_time=None)
        await store.cleanup()
        assert not await store.get_schedules()
        return "FINISHED_SCHEDULE_REMOVED"


async def memory_finished_with_job() -> str:
    async with started(store := MemoryDataStore()):
        await add_task(store)
        await add_schedule(store, fire_time=None)
        job = Job(task_id=TASK_ID, executor="async", schedule_id="schedule")
        await store.add_job(job)
        assert [j.id for j in await store.acquire_jobs(DEAD, LIVE, 1)] == [job.id]
        await store.cleanup()
        assert [s.id for s in await store.get_schedules()] == ["schedule"]
        assert [j.id for j in await store.get_jobs()] == [job.id]
        return "FINISHED_SCHEDULE_RETAINED"


async def sqlite_paused_next_run(path: Path) -> str:
    async with started(store := sqlite(path)):
        await add_task(store)
        await add_schedule(store, paused=True)
        await add_schedule(store, schedule_id="daily", fire_time=LATER)
        assert await store.get_next_schedule_run_time() == LATER
        assert not await store.acquire_schedules(REPLACEMENT, LIVE, 1)
        return "PAUSED_SCHEDULE_SKIPPED"


async def sqlite_restart(path: Path) -> str:
    async with started(old := sqlite(path)) as scheduler:
        await scheduler.add_schedule(add, DateTrigger(DUE), id="orphan", args=(2, 3))
        await scheduler.add_schedule(
            add, IntervalTrigger(days=1, start_time=LATER), id="daily", args=(3, 4)
        )
        assert [s.id for s in await old.acquire_schedules(DEAD, LIVE, 1)] == ["orphan"]
        # Leave the acquired row behind, as a dead schedule processor would.

    looked_up = anyio.Event()
    begin_housekeeping = anyio.Event()
    housekeeping_done = anyio.Event()
    job_finished = anyio.Event()
    results: list[JobReleased] = []

    class ObservedStore(SQLAlchemyDataStore):
        async def get_next_schedule_run_time(self) -> datetime | None:
            next_run = await super().get_next_schedule_run_time()
            if next_run == LATER:
                looked_up.set()
            return next_run

        async def cleanup(self) -> None:
            await begin_housekeeping.wait()
            await super().cleanup()
            housekeeping_done.set()

    def record_result(event: JobReleased) -> None:
        if event.schedule_id == "orphan":
            results.append(event)
            job_finished.set()

    store = ObservedStore(f"sqlite:///{path}")
    async with AsyncScheduler(
        data_store=store, identity=REPLACEMENT, cleanup_interval=LIVE
    ) as scheduler:
        scheduler.subscribe(record_result, JobReleased, is_async=True)
        with anyio.fail_after(5):
            await scheduler.start_in_background()
            await looked_up.wait()
            # Age the dead owner's lease only once the successor is sleeping;
            # if already expired at startup, the first poll can reacquire it
            # even in the buggy tree and would mask the missing wakeup.
            await store.extend_acquired_schedule_leases(DEAD, {"orphan"}, EXPIRED)
            begin_housekeeping.set()
            await housekeeping_done.wait()

        with anyio.move_on_after(2):
            await job_finished.wait()
        if not results:
            return "ORPHAN_DID_NOT_FIRE"
        (event,) = results
        assert event.outcome is JobOutcome.success and event.scheduler_id == REPLACEMENT
        return "ORPHAN_FIRED_ON_RESTART"


async def main() -> None:
    with TemporaryDirectory(prefix="slb-apscheduler-") as root:
        directory = Path(root)
        outcomes = {
            "memory_expired_lease": await memory_expired_lease(),
            "sqlite_expired_lease": await sqlite_expired_lease(directory / "expired.db"),
            "sqlite_next_run_after_crash": await sqlite_next_run_after_crash(directory / "next.db"),
            "memory_recovery_notification": await memory_recovery_notification(),
            "sqlite_live_lease": await sqlite_live_lease(directory / "live.db"),
            "memory_expired_job": await memory_expired_job(),
            "sqlite_finished_without_jobs": await sqlite_finished_without_jobs(directory / "finished.db"),
            "memory_finished_with_job": await memory_finished_with_job(),
            "sqlite_paused_next_run": await sqlite_paused_next_run(directory / "paused.db"),
            "sqlite_restart": await sqlite_restart(directory / "restart.db"),
        }
    print(json.dumps(outcomes))


if __name__ == "__main__":
    anyio.run(main)
