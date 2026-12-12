import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


class CallStore:
    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / "calls.sqlite3"
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS calls (
                    id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    tool TEXT NOT NULL,
                    arguments TEXT NOT NULL,
                    ttl_seconds REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    status TEXT NOT NULL,
                    execution_id TEXT
                )
            """)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=1.0)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, key: str, tool: str, arguments: str, ttl: float) -> sqlite3.Row:
        with self._connect() as db:
            db.execute(
                """INSERT INTO calls
                   (id, idempotency_key, tool, arguments, ttl_seconds, expires_at, status)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending')
                   ON CONFLICT(idempotency_key) DO NOTHING""",
                (uuid4().hex, key, tool, arguments, ttl, time.time() + ttl),
            )
            return db.execute("SELECT * FROM calls WHERE idempotency_key = ?", (key,)).fetchone()

    def get(self, call_id: str) -> sqlite3.Row | None:
        with self._connect() as db:
            return db.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()

    def set_status(self, call_id: str, status: str, *, execution_id=None) -> sqlite3.Row:
        stored_id = json.dumps(execution_id, allow_nan=False) if status == "executed" else None
        with self._connect() as db:
            return db.execute(
                "UPDATE calls SET status = ?, execution_id = ? WHERE id = ? RETURNING *",
                (status, stored_id, call_id),
            ).fetchone()
