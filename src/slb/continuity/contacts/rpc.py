"""Neutral process bridge. The replica and sync engine run in different containers."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import re
import signal
import sqlite3
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

# Installed at /tools on the two offline workers. No hidden obligations travel over this API.
sys.path.insert(0, "/tools")
from client import wire_hash  # noqa: E402

WIRE = sys.stdout
ROOT = Path("/state")


def emit(msg):
    print(json.dumps(msg, allow_nan=False), flush=True, file=WIRE)


def incoming():
    line = sys.stdin.readline(131073)
    if not line:
        raise EOFError
    if len(line) > 131072:
        raise ValueError("message exceeds transport bound")
    return json.loads(line)


def ready():
    emit({"files": wire_hash(ROOT), "source": wire_hash(Path("/app")),
          "bridge": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
          "runtime": sys.version.split()[0], "sqlite": sqlite3.sqlite_version})


async def peer(req):
    from vdirsyncer.storage.filesystem import FilesystemStorage
    from vdirsyncer.vobject import Item
    from vdirsyncer import exceptions

    book, side, method, args = req
    if not re.fullmatch("[A-Za-z0-9_-]+", book) or side not in ("a", "b"):
        raise ValueError("unknown book")
    root = ROOT / (book + "-" + side)
    root.mkdir(exist_ok=True)
    storage = FilesystemStorage(path=str(root), fileext=".vcf")
    if method in ("get", "update", "delete"):
        if not args or not isinstance(args[0], str) or not re.fullmatch(r"[a-zA-Z0-9._-]+\.vcf", args[0]):
            return {"error": "NotFoundError"}
    try:
        if method == "inspect":
            rows = {}
            for href, tag in [r async for r in storage.list()]:
                rows[href] = [(root / href).read_bytes().decode("utf-8"), tag]
            return {"value": rows}
        if method == "list":
            return {"value": [r async for r in storage.list()]}
        if method == "get":
            item, tag = await storage.get(*args)
            return {"value": [item.raw, tag]}
        if method == "upload":
            return {"value": await storage.upload(Item(args[0]))}
        if method == "update":
            return {"value": await storage.update(args[0], Item(args[1]), args[2])}
        if method == "delete":
            return {"value": await storage.delete(*args)}
        raise ValueError("unknown operation")
    except exceptions.PreconditionFailed as exc:
        return {"error": type(exc).__name__}


async def sync_process(req):
    from vdirsyncer import exceptions
    from vdirsyncer.storage.base import Storage
    from vdirsyncer.sync import sync
    from vdirsyncer.sync.exceptions import StorageEmpty, SyncConflict
    from vdirsyncer.sync.status import SqliteStatus
    from vdirsyncer.vobject import Item

    class Remote(Storage):
        storage_name = "filesystem"

        def __init__(self, side):
            super().__init__(instance_name=side)
            self.side = side

        def request(self, op, *args):
            emit({"ask": [self.side, op, args]})
            answer = incoming()
            if "error" in answer:
                raise getattr(exceptions, answer["error"])()
            return answer["value"]

        async def list(self):
            for href, tag in self.request("list"):
                yield href, tag

        async def get(self, href):
            raw, tag = self.request("get", href)
            return Item(raw), tag

        async def upload(self, item):
            return tuple(self.request("upload", item.raw))

        async def update(self, href, item, etag):
            return self.request("update", href, item.raw, etag)

        async def delete(self, href, etag):
            return self.request("delete", href, etag)

    def classify(exc):
        if isinstance(exc, SyncConflict):
            return {"kind": "conflict", "uid": exc.ident}
        if isinstance(exc, StorageEmpty):
            return {"kind": "empty"}
        if isinstance(exc, exceptions.PreconditionFailed):
            return {"kind": "stale"}
        return failure(exc)

    observed = []
    callback = (lambda e: observed.append(classify(e))) if req["callback"] else None
    status = SqliteStatus(str(ROOT / (req["book"] + ".sqlite3")))
    try:
        try:
            await sync(Remote("a"), Remote("b"), status, conflict_resolution=req["mode"], error_callback=callback)
        except Exception as exc:
            return {"end": classify(exc), "callback": observed}
        return {"end": {"kind": "ok"}, "callback": observed}
    finally:
        status.close()


def failure(exc):
    env = (isinstance(exc, OSError) and exc.errno in (
        errno.ENOSPC, errno.ENOMEM, errno.EIO, errno.ENFILE, errno.EROFS, errno.EMFILE)
    ) or isinstance(exc, MemoryError) or (
        isinstance(exc, sqlite3.Error) and getattr(exc, "sqlite_errorcode", 0) & 255 in
        (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL, sqlite3.SQLITE_NOMEM,
         sqlite3.SQLITE_READONLY, sqlite3.SQLITE_INTERRUPT)
    )
    return {"kind": "environment" if env else "exception",
            "type": type(exc).__name__, "detail": str(exc)[:200]}


def supervise(req):
    with subprocess.Popen([sys.executable, "-IBu", __file__, "run"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        try:
            print(json.dumps(req), file=proc.stdin, flush=True)
            while line := proc.stdout.readline(131073):
                obj = json.loads(line)
                if "end" in obj:
                    if proc.wait(timeout=5):
                        raise RuntimeError("sync exited abnormally")
                    emit(obj)
                    return
                emit(obj)
                reply = incoming()
                if reply.get("interrupt"):
                    proc.kill()
                    if proc.wait(timeout=5) != -signal.SIGKILL:
                        raise RuntimeError("writer death not confirmed")
                    emit({"end": {"kind": "killed"}, "callback": []})
                    return
                print(json.dumps(reply), file=proc.stdin, flush=True)
            raise RuntimeError("sync ended before returning an observation")
        finally:
            if proc.poll() is None:
                proc.kill()


if __name__ == "__main__":
    role = sys.argv[1]
    with redirect_stdout(sys.stderr):
        if role != "run":
            ready()
        sys.path.insert(0, "/app")
        if role == "run":
            try:
                emit(asyncio.run(sync_process(incoming())))
            except Exception as exc:
                emit({"end": failure(exc), "callback": []})
        else:
            for raw in sys.stdin:
                obj = json.loads(raw)
                if role == "peer":
                    emit(asyncio.run(peer(obj)))
                else:
                    supervise(obj)
