"""SQLite ledger and transactional outbox, owned by a single DB thread."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar
from uuid import uuid4


_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    tool TEXT NOT NULL,
    arguments TEXT NOT NULL,
    ttl_seconds REAL NOT NULL CHECK (ttl_seconds > 0),
    expires_at REAL NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'denied', 'expired', 'approved', 'executed')),
    execution_id TEXT,
    CHECK ((status = 'executed') = (execution_id IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS outbox (
    call_id TEXT PRIMARY KEY REFERENCES calls(id),
    phase TEXT NOT NULL CHECK (phase IN ('ready', 'in_flight')),
    retry_at REAL NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox(retry_at, call_id);
"""


class Conflict(Exception):
    """An idempotency key names a different proposal."""


class UnknownCall(Exception):
    """No call has the given ID."""


@dataclass(frozen=True)
class Dispatch:
    call_id: str
    tool: str
    arguments: dict[str, Any]
    needs_lookup: bool
    failures: int


class Ledger:
    def __init__(self, conn: sqlite3.Connection):
        self._db = conn

    @contextmanager
    def _transaction(self):
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            yield

    def _find(self, call_id: str) -> sqlite3.Row:
        row = self._db.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
        if row is None:
            raise UnknownCall(call_id)
        return row

    @staticmethod
    def _receipt(row: sqlite3.Row) -> dict[str, Any]:
        receipt = {"id": row["id"], "status": row["status"]}
        if row["status"] == "executed":
            receipt["execution_id"] = json.loads(row["execution_id"])
        return receipt

    def _expire(self, row: sqlite3.Row, now: float) -> sqlite3.Row:
        if row["status"] == "pending" and row["expires_at"] <= now:
            self._db.execute("UPDATE calls SET status = 'expired' WHERE id = ?", (row["id"],))
            return self._find(row["id"])
        return row

    def propose(self, key: str, tool: str, arguments: str, ttl: float) -> dict[str, Any]:
        with self._transaction():
            row = self._db.execute(
                "SELECT * FROM calls WHERE idempotency_key = ?", (key,)
            ).fetchone()
            now = time.time()
            if row is not None:
                if (row["tool"], row["arguments"], row["ttl_seconds"]) != (tool, arguments, ttl):
                    raise Conflict(key)
                return self._receipt(self._expire(row, now))

            call_id = uuid4().hex
            self._db.execute(
                """INSERT INTO calls (id, idempotency_key, tool, arguments, ttl_seconds, expires_at, status)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending')""",
                (call_id, key, tool, arguments, ttl, now + ttl),
            )
            return {"id": call_id, "status": "pending"}

    def inspect(self, call_id: str) -> dict[str, Any]:
        with self._transaction():
            return self._receipt(self._expire(self._find(call_id), time.time()))

    def decide(self, call_id: str, *, approve: bool) -> dict[str, Any]:
        with self._transaction():
            now = time.time()
            row = self._expire(self._find(call_id), now)
            if row["status"] != "pending":
                return self._receipt(row)

            status = "approved" if approve else "denied"
            self._db.execute("UPDATE calls SET status = ? WHERE id = ?", (status, call_id))
            if approve:
                self._db.execute(
                    "INSERT INTO outbox (call_id, phase, retry_at) VALUES (?, 'ready', ?)",
                    (call_id, now),
                )
            return {"id": call_id, "status": status}

    def next_dispatch(self) -> Dispatch | None:
        # The dispatcher is single-owner; no other consumer can claim this row
        # between the SELECT and the phase write. API decisions cannot remove it.
        row = self._db.execute(
            """SELECT o.call_id, o.phase, o.failures, c.tool, c.arguments
               FROM outbox AS o JOIN calls AS c ON c.id = o.call_id
               WHERE o.retry_at <= ? ORDER BY o.retry_at, o.call_id LIMIT 1""",
            (time.time(),),
        ).fetchone()
        if row is None:
            return None
        needs_lookup = row["phase"] == "in_flight"
        if not needs_lookup:
            with self._transaction():
                self._db.execute(
                    "UPDATE outbox SET phase = 'in_flight' WHERE call_id = ?", (row["call_id"],)
                )
        return Dispatch(
            row["call_id"], row["tool"], json.loads(row["arguments"]), needs_lookup, row["failures"]
        )

    def in_flight_ids(self) -> list[str]:
        return [
            row["call_id"]
            for row in self._db.execute("SELECT call_id FROM outbox WHERE phase = 'in_flight'")
        ]

    def defer(self, call_id: str, delay: float) -> None:
        with self._transaction():
            self._db.execute(
                "UPDATE outbox SET failures = failures + 1, retry_at = ? WHERE call_id = ?",
                (time.time() + delay, call_id),
            )

    def finish(self, call_id: str, execution_id: str) -> None:
        with self._transaction():
            self._db.execute(
                "UPDATE calls SET status = 'executed', execution_id = ? WHERE id = ?",
                (execution_id, call_id),
            )
            self._db.execute("DELETE FROM outbox WHERE call_id = ?", (call_id,))


_T = TypeVar("_T")


class DBLane:
    """Run short SQLite operations off the event loop, on the connection's thread."""

    def __init__(self, pool: ThreadPoolExecutor):
        self._pool = pool

    async def run(self, fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, lambda: fn(*args, **kwargs))


@asynccontextmanager
async def open_ledger(data_dir: Path):
    def open_connection() -> sqlite3.Connection:
        data_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(data_dir / "gateway.sqlite3", isolation_level=None, timeout=1.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(_SCHEMA)
            return conn
        except BaseException:
            conn.close()
            raise

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="gateway-db") as pool:
        lane = DBLane(pool)
        conn = await lane.run(open_connection)
        try:
            yield lane, Ledger(conn)
        finally:
            await lane.run(conn.close)
