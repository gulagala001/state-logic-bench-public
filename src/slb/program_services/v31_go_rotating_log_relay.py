"""Exercise a pull relay via HTTP and actual writers, file handles and process boundaries."""

from __future__ import annotations

import http.client
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from slb.program_services import register_program_service
from slb.program_services._v3_helpers import (
    barrier_wave,
    http_json,
    pick_free_port,
    wait_http_ready,
    with_sigstop_pause,
)
from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise CandidateProgramError(message)


def _append(path: Path, data: str) -> None:
    with path.open("ab") as f:
        f.write(data.encode())


def _rotate(path: Path) -> None:
    generations = [p for p in path.parent.glob(path.name + ".*") if p.suffix[1:].isdigit()]
    for p in sorted(generations, key=lambda p: int(p.suffix[1:]), reverse=True):
        p.rename(p.with_suffix(f".{int(p.suffix[1:]) + 1}"))
    path.rename(path.with_name(path.name + ".1"))
    path.touch()


class _Relay:
    def __init__(self, ctx: ProgramServiceContext):
        self.ctx = ctx
        self.binary = ctx.build_go_binary()
        self.inputs = ctx.workdir / "input"
        self.state = ctx.workdir / "state"
        self.inputs.mkdir()
        self.state.mkdir()
        self.tokens: set[str] = set()
        self.nonce = uuid4().hex[:10]

    def source(self, label: str) -> Path:
        return self.inputs / f"{label}-{self.nonce}.log"

    def start(self) -> None:
        port = pick_free_port()
        self.url = f"http://127.0.0.1:{port}"
        self.proc = self.ctx.spawn([
            str(self.binary), "--port", str(port),
            "--input-dir", str(self.inputs), "--data-dir", str(self.state),
        ])
        wait_http_ready(self.ctx, self.url, self.proc)

    def kill(self) -> None:
        _require(self.ctx.sigkill(self.proc), "relay was not live at the crash boundary")

    def request(self, src: Path, action: str, body=None, timeout: float = 6):
        try:
            return http_json(self.url, "GET" if body is None else "POST",
                             f"/streams/{src.stem}/{action}", body=body,
                             timeout=min(timeout, self.ctx.remaining()))
        except (OSError, http.client.HTTPException) as exc:
            raise CandidateProgramError(f"{src.stem}/{action}: {exc}") from exc

    def next(self, src: Path, wait_ms=4000) -> tuple[str, str]:
        code, row = self.request(src, f"next?wait_ms={wait_ms}", timeout=wait_ms / 1000 + 3)
        _require(200 <= code < 300 and isinstance(row, dict)
                 and isinstance(row.get("line"), str)
                 and isinstance(row.get("token"), str) and bool(row["token"]),
                 f"{src.stem}: missing or malformed delivery (HTTP {code})")
        return row["token"], row["line"]

    def empty(self, src: Path) -> None:
        code, _ = self.request(src, "next?wait_ms=250")
        _require(code == 204, f"{src.stem}: exposed a fragment, unrelated file or extra delivery (HTTP {code})")

    def ack(self, src: Path, token: str) -> bool:
        code, _ = self.request(src, "ack", {"token": token})
        _require(200 <= code < 300 or 400 <= code < 500, f"{src.stem}: acknowledgement failed (HTTP {code})")
        return 200 <= code < 300

    def claim(self, src: Path, expected: str, wait_ms=4000) -> str:
        token, line = self.next(src, wait_ms)
        _require(line == expected, f"{src.stem}: expected {expected[:80]!r}, got {line[:80]!r}")
        _require(token not in self.tokens, f"{src.stem}: token reused for another record")
        self.tokens.add(token)
        return token

    def take(self, src: Path, expected: str, wait_ms=4000) -> str:
        token = self.claim(src, expected, wait_ms)
        _require(self.ack(src, token), f"{src.stem}: refused the outstanding record")
        return token

    def drain(self, src: Path, *files: tuple[str, ...]) -> None:
        # Keep every possible assignment to generations: two different files
        # can start with identical lines and neither generation has priority.
        possible = {files}
        for _ in range(sum(map(len, files))):
            token, line = self.next(src)
            possible = {
                state[:i] + (rows[1:],) + state[i + 1:]
                for state in possible for i, rows in enumerate(state) if rows and rows[0] == line
            }
            _require(bool(possible), f"{src.stem}: unexpected or reordered line {line[:80]!r}")
            _require(token not in self.tokens, f"{src.stem}: token reused during rotation")
            self.tokens.add(token)
            _require(self.ack(src, token), f"{src.stem}: could not advance a rotated log")
        self.empty(src)


class _LogRelaySpec:
    name = "v31_go_rotating_log_relay"
    profile_revisions = {"functional": 2}
    max_in_flight = 8
    crash_scenarios = ("unacknowledged_head", "offline_rotation", "paused_writers")

    def functional(self, ctx: ProgramServiceContext) -> None:
        r = _Relay(ctx)
        src = r.source("frontend")
        src.write_bytes(b"opening\npart")
        src.with_name(src.name + ".bak").write_bytes(b"not a record\n")
        r.start()
        head = r.claim(src, "opening")
        _require(r.next(src) == (head, "opening"), "reading moved the outstanding head")
        _require(r.ack(src, head) and not r.ack(src, head), "a repeated acknowledgement advanced the cursor")
        r.empty(src)
        long = "消息-" + "x" * (96 * 1024)
        tail = f"ial\n\nrepeat\nrepeat\n{long}\n"
        _append(src, tail)
        r.drain(src, ("partial", "", "repeat", "repeat", long))
        _require(src.read_bytes() == b"opening\npart" + tail.encode(), "relay changed the writer's input")
        ctx.checkpoint("line_boundaries")

        # A snapshot must include complete lines already on disk, even on
        # first contact. It need not wait for an unfinished UTF-8 character.
        snap = r.source("snapshot")
        suffix = "雪".encode()
        snap.write_bytes(b"entry\r\n" + suffix[:1])
        r.take(snap, "entry\r", wait_ms=0)
        _require(r.request(snap, "next?wait_ms=0")[0] == 204, "snapshot exposed a partial character")
        with snap.open("ab") as writer:
            writer.write(suffix[1:] + b"\n")
        r.take(snap, "雪", wait_ms=0)
        ctx.checkpoint("zero_wait_snapshot")

        with src.open("ab", buffering=0) as writer:
            writer.write(b"legacy\nlate-")
            old = r.claim(src, "legacy")
            _rotate(src)
            _append(src, "fresh\nsecond\n")
            writer.write(b"append\nlast\n")
            _require(r.next(src) == (old, "legacy"), "renaming displaced an outstanding record")
            _require(r.ack(src, old), "could not confirm a renamed record")
            r.drain(src, ("late-append", "last"), ("fresh", "second"))
        ctx.checkpoint("old_writer")

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        r = _Relay(ctx)
        src, peer = r.source("api"), r.source("api-2")
        _append(src, "identical\nidentical\nlast\n")
        _append(peer, "identical\n")
        r.start()
        first = r.claim(src, "identical")
        other = r.claim(peer, "identical")
        _require(not r.ack(peer, first) and not r.ack(src, other), "accepted a token from another source")
        observed = barrier_wave(ctx, [lambda: r.next(src)] * self.max_in_flight)
        _require(set(observed) == {(first, "identical")}, "concurrent readers observed different heads")
        accepted = barrier_wave(ctx, [lambda: r.ack(src, first)] * self.max_in_flight)
        _require(sum(accepted) == 1, "concurrent acknowledgement did not have exactly one winner")
        second = r.claim(src, "identical")
        _require(not r.ack(src, first) and r.ack(src, second), "a late token consumed an identical new line")
        r.take(src, "last")
        r.empty(src)
        ctx.checkpoint("single_advance")

        # Leave the poll open while operating on a blocked consumer and a new source.
        waiting, fast = r.source("watch"), r.source("new")
        waiting.touch()
        with ThreadPoolExecutor(max_workers=1) as pool:
            watch = pool.submit(r.next, waiting, 15000)
            try:
                time.sleep(0.15)
                _append(peer, "backlog\n")
                _rotate(peer)
                _append(peer, "live\n")
                _append(fast, "before\nafter\n")
                r.take(fast, "before")
                r.take(fast, "after")
                _require(r.next(peer) == (other, "identical"), "backpressure changed a delivery")
                _require(r.ack(peer, other), "unrelated long poll blocked acknowledgement")
                r.drain(peer, ("backlog",), ("live",))
                _require(not watch.done(), "empty long poll ended before new data or blocked independent work")
            finally:
                _append(waiting, "wake\n")
            try:
                token, line = watch.result(timeout=min(7, ctx.remaining()))
            except TimeoutError as exc:
                raise CandidateProgramError("long poll did not wake on append") from exc
            _require(line == "wake" and token not in r.tokens and r.ack(waiting, token),
                     "long poll did not deliver the new line")
        ctx.checkpoint("backpressure_and_wakeup")

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        r = _Relay(ctx)
        src = r.source("worker")
        _append(src, "done\nopen\nqueued\n未")
        r.start()
        committed = r.take(src, "done")
        pending = r.claim(src, "open")
        r.kill()
        _rotate(src)
        _append(src, "fresh\n")
        r.start()
        _require(r.next(src) == (pending, "open"), "restart displaced the outstanding head")
        _require(not r.ack(src, committed) and r.ack(src, pending), "restart broke acknowledgement identity")
        r.kill()  # No grace period for asynchronously saving a successful ACK.
        ctx.checkpoint("unacknowledged_head")

        _append(src.with_suffix(".log.1"), "完\n")
        _rotate(src)
        _append(src, "newest\n")
        r.start()
        _require(not r.ack(src, pending), "successful acknowledgement was lost across SIGKILL")
        r.drain(src, ("queued", "未完"), ("fresh",), ("newest",))
        ctx.checkpoint("offline_rotation")

        with src.open("ab", buffering=0) as writer:
            writer.write(b"before-pause\n")
            r.take(src, "before-pause")
            def rotate_twice() -> None:
                writer.write(b"same\nold")
                _rotate(src)
                _append(src, "same\nmiddle\n")
                _rotate(src)
                _append(src, "same\ncurrent\n")
                writer.write(b"-tail\n")
            with_sigstop_pause(r.proc, rotate_twice)
            r.drain(src, ("same", "old-tail"), ("same", "middle"), ("same", "current"))
        ctx.checkpoint("paused_writers")


register_program_service(_LogRelaySpec())
