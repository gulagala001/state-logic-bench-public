"""Public client bridge. Runs in a networkless container. No answers or grading here."""

from __future__ import annotations

import errno
import hashlib
import json
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path

FIELDS = ("message_id", "data", "in_time", "status", "lock_time", "done_time",
          "idempotency_key", "claim_id")
METHODS = {
    "get", "put", "pop", "peek", "done", "mark_failed", "retry", "handoff",
    "prune", "forget", "list_locked", "list_failed", "empty", "full",
    "ready_count", "locked_count", "done_count", "failed_count", "stored_count",
    "active_count", "qsize",
}


def wire_hash(root: Path):
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("unexpected non-regular entry")
        if path.is_file():
            with path.open("rb") as stream:
                files[path.relative_to(root).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def emit(response):
    print(json.dumps(response, allow_nan=False), flush=True)


def serialize(value):
    if value is None or isinstance(value, (bool, int, str)):
        return value
    result = {key: getattr(value, key) for key in FIELDS if hasattr(value, key)}
    if "status" in result:
        result["status"] = result["status"].name
    return result


class Connection:
    def __init__(self):
        self.queue = self.transaction = self.module = None

    def call(self, op, args, kwargs):
        if op == "open":
            self.call("close", [], {})
            import litequeue

            self.module = litequeue
            self.queue = litequeue.LiteQueue("/state/" + args[0] + ".sqlite3", **kwargs)
            return None
        if op == "close":
            if self.queue is not None:
                if self.transaction is not None:
                    self.call("rollback", [], {})
                self.queue.close()
                self.queue = None
            return None
        if op == "begin":
            tx = self.queue.transaction("IMMEDIATE")
            tx.__enter__()
            self.transaction = tx
            return None
        if op in ("rollback", "commit"):
            tx, self.transaction = self.transaction, None
            if op == "rollback":
                tx.__exit__(ValueError, ValueError("cancelled by caller"), None)
            else:
                tx.__exit__(None, None, None)
            return None
        if op not in METHODS:
            raise ValueError("unsupported public method")
        result = getattr(self.queue, op)(*args, **kwargs)
        if op.startswith("list_"):
            return [serialize(item) for item in result]
        return serialize(result)

    def execute(self, request):
        op, args, kwargs = request
        try:
            result = self.call(op, args, kwargs)
            json.dumps(result, allow_nan=False)
            return {"value": result}
        except Exception as exc:
            sql_code = getattr(exc, "sqlite_errorcode", 0) & 255 if isinstance(exc, sqlite3.Error) else None
            if (sql_code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL,
                             sqlite3.SQLITE_NOMEM, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_INTERRUPT)
                    or isinstance(exc, MemoryError)
                    or isinstance(exc, OSError) and exc.errno in (
                        errno.ENOSPC, errno.ENOMEM, errno.EIO, errno.ENFILE, errno.EROFS, errno.EMFILE)):
                return {"unobserved": type(exc).__name__, "detail": str(exc)[:180]}
            # Catchable public exceptions, not an implementation's private class name.
            types = []
            for name in ("IdempotencyConflict", "KeyRetired"):
                typ = getattr(self.module, name, None)
                if isinstance(typ, type) and issubclass(typ, ValueError) and isinstance(exc, typ):
                    types.append(name)
            for typ in (sqlite3.IntegrityError, TypeError):
                if isinstance(exc, typ):
                    types.append(typ.__name__)
            return {"error": type(exc).__name__, "matches": types, "detail": str(exc)[:240]}


def worker():
    sys.path.insert(0, "/submission")
    conn = Connection()
    for line in sys.stdin:
        request = json.loads(line)
        if request.pop("barrier"):
            emit({"ready": True})
            if sys.stdin.readline() != "go\n":
                raise RuntimeError("cancelled rendezvous")
        start = time.monotonic_ns()
        with redirect_stdout(sys.stderr):
            response = conn.execute(request["command"])
        emit({**response, "start_ns": start, "end_ns": time.monotonic_ns()})


def receive(proc):
    line = proc.stdout.readline(65537)
    if not line or len(line) > 65536:
        raise RuntimeError("worker exited or exceeded response bound")
    return json.loads(line)


def send(proc, message):
    proc.stdin.write(message + "\n")
    proc.stdin.flush()


def supervisor():
    clients = {}
    emit({"protocol": 1, "sqlite": sqlite3.sqlite_version, "python": sys.version.split()[0],
          "source": wire_hash(Path("/submission")), "installation": wire_hash(Path("/state")),
          "bridge": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})
    try:
        for line in sys.stdin:
            batch = json.loads(line)
            if "kill" in batch:
                proc = clients.pop(batch["kill"])
                if proc.poll() is not None:
                    raise RuntimeError("writer disappeared before crash cut")
                proc.kill()
                rc = proc.wait(timeout=4)
                emit({"killed": rc == -signal.SIGKILL})
                continue
            group = []
            for name, command in batch["calls"]:
                if name not in clients:
                    clients[name] = subprocess.Popen(
                        [sys.executable, "-IBu", __file__, "worker"],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                    )
                group.append((clients[name], command))
            race = len(group) > 1
            for proc, command in group:
                send(proc, json.dumps({"command": command, "barrier": race}))
            if race:
                for proc, _ in group:
                    if receive(proc) != {"ready": True}:
                        raise RuntimeError("worker did not reach barrier")
                for proc, _ in group:
                    send(proc, "go")
            emit({"results": [receive(proc) for proc, _ in group]})
    finally:
        for proc in clients.values():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=4)


if __name__ == "__main__":
    if sys.argv[1:] == ["worker"]:
        worker()
    else:
        supervisor()
