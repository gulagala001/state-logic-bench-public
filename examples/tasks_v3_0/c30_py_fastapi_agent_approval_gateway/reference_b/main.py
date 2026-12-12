"""Loopback FastAPI service for durable human approval of agent tool calls."""

from __future__ import annotations

import argparse
import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from dispatcher import Dispatcher, Executor, probe_restart
from store import Conflict, UnknownCall, open_ledger


class Proposal(BaseModel):
    idempotency_key: str
    tool: str
    arguments: dict[str, Any]
    ttl_seconds: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]


def create_app(data_dir: Path, executor_url: str) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with (
            open_ledger(data_dir) as (lane, ledger),
            httpx.AsyncClient(base_url=executor_url.rstrip("/") + "/", trust_env=False) as client,
            asyncio.TaskGroup() as tasks,
        ):
            executor = Executor(client)
            dispatcher = Dispatcher(lane, ledger, executor)
            app.state.lane, app.state.ledger, app.state.dispatcher = lane, ledger, dispatcher
            recovery = tasks.create_task(probe_restart(lane, ledger, executor))
            delivery = tasks.create_task(dispatcher.run(recovery))
            try:
                yield
            finally:
                delivery.cancel()
                recovery.cancel()

    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/calls")
    async def propose(body: Proposal) -> dict[str, Any]:
        try:
            arguments = json.dumps(body.arguments, sort_keys=True, separators=(",", ":"), allow_nan=False)
            body.idempotency_key.encode("utf-8")
            body.tool.encode("utf-8")
        except (ValueError, RecursionError) as exc:
            raise HTTPException(422, "Expected a valid JSON proposal") from exc
        try:
            return await app.state.lane.run(
                app.state.ledger.propose, body.idempotency_key, body.tool, arguments, body.ttl_seconds
            )
        except Conflict as exc:
            raise HTTPException(409, "Idempotency key already belongs to another proposal") from exc

    @app.get("/calls/{call_id}")
    async def inspect(call_id: str) -> dict[str, Any]:
        try:
            return await app.state.lane.run(app.state.ledger.inspect, call_id)
        except UnknownCall as exc:
            raise HTTPException(404, "Unknown call") from exc

    async def decide(call_id: str, approve: bool) -> dict[str, Any]:
        try:
            receipt = await app.state.lane.run(app.state.ledger.decide, call_id, approve=approve)
        except UnknownCall as exc:
            raise HTTPException(404, "Unknown call") from exc
        if approve and receipt["status"] == "approved":
            app.state.dispatcher.wakeup.set()
        return receipt

    @app.post("/calls/{call_id}/approve")
    async def approve(call_id: str) -> dict[str, Any]:
        return await decide(call_id, True)

    @app.post("/calls/{call_id}/deny")
    async def deny(call_id: str) -> dict[str, Any]:
        return await decide(call_id, False)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--executor-url", required=True)
    args = parser.parse_args()
    uvicorn.run(create_app(args.data_dir, args.executor_url), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
