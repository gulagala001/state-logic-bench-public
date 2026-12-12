"""Loopback FastAPI service for tool proposals and operator decisions."""

import argparse
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from dispatcher import Dispatcher
from executor import ExecutorClient
from store import IdempotencyConflict, Store


class Proposal(BaseModel):
    idempotency_key: str
    tool: str
    arguments: dict[str, Any]
    ttl_seconds: Annotated[float, Field(gt=0, strict=True, allow_inf_nan=False)]


def create_app(data_dir: Path, executor_url: str) -> FastAPI:
    store = Store(data_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store.initialize()
        executor = ExecutorClient(executor_url)
        try:
            dispatcher = Dispatcher(store, executor)
            dispatcher.start()
            app.state.dispatcher = dispatcher
            try:
                yield
            finally:
                dispatcher.close()
        finally:
            executor.close()

    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    @app.post("/calls")
    def submit(proposal: Proposal) -> dict:
        try:
            proposal.idempotency_key.encode("utf-8")
            proposal.tool.encode("utf-8")
            arguments_json = json.dumps(
                proposal.arguments, sort_keys=True, separators=(",", ":"), allow_nan=False
            )
        except ValueError as exc:
            raise HTTPException(422, "Proposal must contain valid JSON values and strings") from exc
        try:
            return store.submit(
                proposal.idempotency_key, proposal.tool, arguments_json, proposal.ttl_seconds
            )
        except IdempotencyConflict as exc:
            raise HTTPException(409, "Idempotency key already belongs to another proposal") from exc

    def require_call(receipt: dict | None) -> dict:
        if receipt is None:
            raise HTTPException(404, "Call not found")
        return receipt

    @app.get("/calls/{call_id}")
    def inspect(call_id: str) -> dict:
        return require_call(store.inspect(call_id))

    @app.post("/calls/{call_id}/approve")
    def approve(call_id: str, tasks: BackgroundTasks, request: Request) -> dict:
        receipt, changed = store.decide(call_id, "approved")
        if changed:
            tasks.add_task(request.app.state.dispatcher.offer, call_id)
        return require_call(receipt)

    @app.post("/calls/{call_id}/deny")
    def deny(call_id: str) -> dict:
        receipt, _ = store.decide(call_id, "denied")
        return require_call(receipt)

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
