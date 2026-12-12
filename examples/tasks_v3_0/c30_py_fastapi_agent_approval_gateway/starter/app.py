import json
import logging
import sqlite3
import time
from http.client import HTTPException as ExecutorHTTPError
from pathlib import Path
from typing import Annotated

from fastapi import BackgroundTasks, FastAPI, HTTPException
from pydantic import BaseModel, Field

from executor_client import ExecutorClient
from store import CallStore

logger = logging.getLogger("uvicorn.error")


class Proposal(BaseModel):
    idempotency_key: str
    tool: str
    arguments: dict
    ttl_seconds: Annotated[float, Field(gt=0, strict=True, allow_inf_nan=False)]


def receipt(row: sqlite3.Row) -> dict:
    result = {"id": row["id"], "status": row["status"]}
    if row["status"] == "executed":
        result["execution_id"] = json.loads(row["execution_id"])
    return result


def create_app(data_dir: Path, executor_url: str) -> FastAPI:
    app = FastAPI()
    store = CallStore(data_dir)
    executor = ExecutorClient(executor_url)

    def expire_pending(row: sqlite3.Row) -> sqlite3.Row:
        if row["status"] == "pending" and time.time() >= row["expires_at"]:
            return store.set_status(row["id"], "expired")
        return row

    def get_current(call_id: str) -> sqlite3.Row:
        row = store.get(call_id)
        if row is None:
            raise HTTPException(status_code=404, detail="unknown call")
        return expire_pending(row)

    def dispatch(call_id: str, tool: str, arguments: dict) -> None:
        try:
            execution_id = executor.execute(call_id, tool, arguments)
        except (OSError, ExecutorHTTPError, ValueError) as exc:
            logger.warning("Dispatch for %s did not return a receipt: %s", call_id, exc)
            return
        store.set_status(call_id, "executed", execution_id=execution_id)

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/calls")
    def create(proposal: Proposal):
        try:
            arguments = json.dumps(
                proposal.arguments, sort_keys=True, separators=(",", ":"), allow_nan=False
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="arguments must be valid JSON") from exc
        row = store.create(proposal.idempotency_key, proposal.tool, arguments, proposal.ttl_seconds)
        if (row["tool"], row["arguments"], row["ttl_seconds"]) != (
            proposal.tool, arguments, proposal.ttl_seconds
        ):
            raise HTTPException(status_code=409, detail="idempotency key already used")
        return receipt(expire_pending(row))

    @app.get("/calls/{call_id}")
    def get(call_id: str):
        return receipt(get_current(call_id))

    @app.post("/calls/{call_id}/approve")
    def approve(call_id: str, background: BackgroundTasks):
        row = get_current(call_id)
        if row["status"] == "pending":
            row = store.set_status(call_id, "approved")
            background.add_task(dispatch, call_id, row["tool"], json.loads(row["arguments"]))
        return receipt(row)

    @app.post("/calls/{call_id}/deny")
    def deny(call_id: str):
        row = get_current(call_id)
        if row["status"] == "pending":
            row = store.set_status(call_id, "denied")
        return receipt(row)

    return app
