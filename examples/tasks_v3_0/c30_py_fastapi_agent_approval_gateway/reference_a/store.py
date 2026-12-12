"""The call row is the durable decision, dispatch lease, and receipt."""

import json
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


class IdempotencyConflict(Exception):
    pass


@dataclass(frozen=True)
class Claim:
    call_id: str
    tool: str
    arguments_json: str
    token: str
    attempt: int


def _receipt(row: sqlite3.Row, status: str | None = None) -> dict:
    result = {"id": row["id"], "status": status or row["status"]}
    if result["status"] == "executed":
        result["execution_id"] = json.loads(row["execution_id_json"])
    return result


class Store:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "gateway.sqlite3"

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=2.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS calls (
                    id TEXT PRIMARY KEY NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    tool TEXT NOT NULL,
                    arguments_json TEXT NOT NULL,
                    ttl_seconds REAL NOT NULL,
                    deadline REAL NOT NULL,
                    status TEXT NOT NULL CHECK (status IN
                        ('pending', 'approved', 'denied', 'expired', 'executed')),
                    execution_id_json TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0,
                    lease_token TEXT,
                    lease_until REAL,
                    CHECK ((status = 'executed') = (execution_id_json IS NOT NULL)),
                    CHECK ((lease_token IS NULL) = (lease_until IS NULL)),
                    CHECK (lease_token IS NULL OR status = 'approved')
                );
                CREATE INDEX IF NOT EXISTS due_calls ON calls (retry_at, id)
                    WHERE status = 'approved';
            """)

    @contextmanager
    def _write(self):
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            with conn:  # Commit on return, roll back on exceptions.
                yield conn

    def submit(self, key: str, tool: str, arguments_json: str, ttl: float) -> dict:
        with self._write() as conn:
            row = conn.execute(
                "SELECT * FROM calls WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if row is not None:
                if (row["tool"], row["arguments_json"], row["ttl_seconds"]) != (
                    tool, arguments_json, ttl
                ):
                    raise IdempotencyConflict
                return self._observe(conn, row, time.time())

            call_id = uuid4().hex
            conn.execute(
                """INSERT INTO calls (id, idempotency_key, tool, arguments_json,
                                      ttl_seconds, deadline, status)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending')""",
                (call_id, key, tool, arguments_json, ttl, time.time() + ttl),
            )
            return {"id": call_id, "status": "pending"}

    @staticmethod
    def _observe(conn: sqlite3.Connection, row: sqlite3.Row, now: float) -> dict:
        if row["status"] == "pending" and row["deadline"] <= now:
            conn.execute("UPDATE calls SET status = 'expired' WHERE id = ?", (row["id"],))
            return _receipt(row, "expired")
        return _receipt(row)

    @staticmethod
    def _get(conn: sqlite3.Connection, call_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()

    def inspect(self, call_id: str) -> dict | None:
        with self._write() as conn:
            row = self._get(conn, call_id)
            return self._observe(conn, row, time.time()) if row is not None else None

    def decide(self, call_id: str, decision: str) -> tuple[dict | None, bool]:
        with self._write() as conn:
            row = self._get(conn, call_id)
            if row is None:
                return None, False
            # Expiry and both operator decisions arbitrate under the same writer lock.
            now = time.time()
            current = self._observe(conn, row, now)
            if current["status"] != "pending":
                return current, False
            # New approvals queue by time alongside older retries.
            conn.execute(
                "UPDATE calls SET status = ?, retry_at = ? WHERE id = ?",
                (decision, now, call_id),
            )
            return _receipt(row, decision), True

    def due(self, limit: int) -> list[str]:
        now = time.time()
        with closing(self._connect()) as conn:
            return [row["id"] for row in conn.execute(
                """SELECT id FROM calls
                   WHERE status = 'approved' AND retry_at <= ?
                     AND (lease_token IS NULL OR lease_until <= ?)
                   ORDER BY retry_at, id LIMIT ?""",
                (now, now, limit),
            )]

    def claim(self, call_id: str, lease_seconds: float) -> Claim | None:
        with self._write() as conn:
            row = self._get(conn, call_id)
            now = time.time()
            if row is None or row["status"] != "approved" or row["retry_at"] > now:
                return None
            if row["lease_token"] is not None and row["lease_until"] > now:
                return None
            token = uuid4().hex
            attempt = row["attempts"] + 1
            # This commits BEFORE any HTTP. A later claimant must assume that the
            # preceding process might have sent a POST, even if it died immediately.
            conn.execute(
                """UPDATE calls SET attempts = ?, lease_token = ?, lease_until = ?
                   WHERE id = ?""",
                (attempt, token, now + lease_seconds, call_id),
            )
            return Claim(call_id, row["tool"], row["arguments_json"], token, attempt)

    def finish(self, claim: Claim, execution_id: object) -> None:
        execution_id_json = json.dumps(execution_id, allow_nan=False)
        with self._write() as conn:
            conn.execute(
                """UPDATE calls SET status = 'executed', execution_id_json = ?,
                       lease_token = NULL, lease_until = NULL
                   WHERE id = ? AND status = 'approved' AND lease_token = ?""",
                (execution_id_json, claim.call_id, claim.token),
            )

    def defer(self, claim: Claim, delay: float) -> None:
        with self._write() as conn:
            conn.execute(
                """UPDATE calls SET retry_at = ?, lease_token = NULL, lease_until = NULL
                   WHERE id = ? AND status = 'approved' AND lease_token = ?""",
                (time.time() + delay, claim.call_id, claim.token),
            )
