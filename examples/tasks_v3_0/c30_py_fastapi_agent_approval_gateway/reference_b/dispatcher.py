"""Autonomous executor delivery and a separate restart receipt probe."""

from __future__ import annotations

import asyncio
import json
from enum import Enum, auto
from urllib.parse import quote

import httpx

from store import DBLane, Dispatch, Ledger


HTTP_DEADLINE = 0.5
IDLE_POLL = 0.04
RECOVERY_BATCH = 8


class Lookup(Enum):
    MISSING = auto()
    UNAVAILABLE = auto()


class Executor:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response | None:
        try:
            async with asyncio.timeout(HTTP_DEADLINE):
                return await self.client.request(method, path, **kwargs)
        except (httpx.RequestError, TimeoutError):
            return None

    @staticmethod
    def _receipt(response: httpx.Response | None) -> str | None:
        if response is None or not response.is_success:
            return None
        try:
            body = response.json()
            if isinstance(body, dict) and body.get("execution_id") is not None:
                return json.dumps(body["execution_id"], allow_nan=False)
        except (ValueError, RecursionError):
            pass
        return None

    async def lookup(self, call_id: str) -> str | Lookup:
        response = await self._request("GET", f"executions/{quote(call_id, safe='')}")
        if response is not None and response.status_code == 404:
            return Lookup.MISSING
        receipt = self._receipt(response)
        return receipt if receipt is not None else Lookup.UNAVAILABLE

    async def execute(self, job: Dispatch) -> str | None:
        content = json.dumps({"id": job.call_id, "tool": job.tool, "arguments": job.arguments})
        return self._receipt(await self._request(
            "POST", "execute", content=content, headers={"Content-Type": "application/json"}
        ))


async def probe_restart(lane: DBLane, ledger: Ledger, executor: Executor) -> None:
    """Resolve committed but unsettled work, without sending any executions.

    A miss is not authorization to replay later: leave that row in flight so
    the live dispatcher must get its own fresh lookup before retrying it.
    """
    async def probe(call_id: str) -> None:
        receipt = await executor.lookup(call_id)
        if isinstance(receipt, str):
            await lane.run(ledger.finish, call_id, receipt)

    ids = await lane.run(ledger.in_flight_ids)
    for offset in range(0, len(ids), RECOVERY_BATCH):
        async with asyncio.TaskGroup() as batch:
            for call_id in ids[offset:offset + RECOVERY_BATCH]:
                batch.create_task(probe(call_id))


class Dispatcher:
    def __init__(self, lane: DBLane, ledger: Ledger, executor: Executor):
        self.lane = lane
        self.ledger = ledger
        self.executor = executor
        self.wakeup = asyncio.Event()

    async def _dispatch(self, job: Dispatch) -> None:
        receipt: str | None = None
        if job.needs_lookup:
            found = await self.executor.lookup(job.call_id)
            if isinstance(found, str):
                receipt = found
            elif found is Lookup.MISSING:
                receipt = await self.executor.execute(job)
            # An unavailable lookup cannot tell us that a replay is safe.
        else:
            receipt = await self.executor.execute(job)

        if receipt is None:
            delay = 0.05 * (2 ** min(job.failures, 3))
            await self.lane.run(self.ledger.defer, job.call_id, delay)
        else:
            await self.lane.run(self.ledger.finish, job.call_id, receipt)

    async def run(self, recovery: asyncio.Task[None]) -> None:
        # API service is already independent of this barrier; it can enqueue
        # work while the startup probe owns the existing in-flight entries.
        await recovery
        while True:
            self.wakeup.clear()
            job = await self.lane.run(self.ledger.next_dispatch)
            if job is not None:
                await self._dispatch(job)
            else:
                try:
                    await asyncio.wait_for(self.wakeup.wait(), timeout=IDLE_POLL)
                except TimeoutError:
                    pass
