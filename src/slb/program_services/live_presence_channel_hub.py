"""Black-box verifier for the local channel hub.

Real-world analogues: Centrifugo's channel presence and history/recovery
(https://centrifugal.dev/docs/server/channels and
https://centrifugal.dev/docs/server/history_and_recovery), including
missed deliveries after a disconnect (centrifugal/centrifugo#510). All
observations are through independent invocations of the public CLI.
"""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext

from . import register_program_service
from ._common import _command_wave


_Args = tuple[str | int | Path, ...]
_Member = dict[str, str | int]
_Event = dict[str, str | int]
_SAFE = 2**53 - 1
_RECOVERY_HORIZON = 8.0  # Allow ordinary startup variance, not a stale writer lease to linger.


def _require(condition: bool, check: str, message: str) -> None:
    if not condition:
        raise CandidateProgramError(f"{check}: {message}")


def _object(text: str | bytes, check: str) -> dict:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise CandidateProgramError(f"{check}: expected one JSON object, got {text[:220]!r}") from exc
    _require(isinstance(value, dict), check, "expected a JSON object")
    return value


def _matches(actual: dict, expected: dict) -> bool:
    return all(type(actual.get(k)) is type(v) and actual[k] == v for k, v in expected.items())


def _ok(result: subprocess.CompletedProcess[str], check: str, channel: str, *, debug: bool = False) -> dict:
    _require(result.returncode == 0, check, f"exit {result.returncode}: {result.stderr[-350:]!r}")
    view = _object(result.stdout, check)
    _require(view.get("channel") == channel, check, f"expected channel {channel!r}")
    if not debug and "commit_pause" in result.stderr:
        for line in result.stderr.splitlines():
            try:
                marker = json.loads(line)
            except (ValueError, RecursionError):
                continue
            _require(not isinstance(marker, dict) or marker.get("event") != "commit_pause",
                     check, "debug marker without debug flags")
    return view


def _error(result: subprocess.CompletedProcess[str], check: str, code: str | None) -> None:
    _require(result.returncode > 0, check, f"expected {code or 'an I/O error'} with nonzero exit; got {result.returncode}")
    _require(not result.stdout.strip(), check, "error returned a stdout receipt")
    actual = _object(result.stderr, check).get("error")
    if code is None:
        _require(isinstance(actual, str) and bool(actual) and actual not in {
            "BAD_ARGS", "LEASE_INACTIVE", "MSG_ID_CONFLICT",
        }, check, f"expected an I/O error, got {actual!r}")
    else:
        _require(actual == code, check, f"expected {code}, got {actual!r}")


def _who(user: str, session: str) -> _Args:
    return "--user-id", user, "--session-id", session


def _join(user: str, session: str, now: int, ttl: int) -> _Args:
    return "join", *_who(user, session), "--now-ms", now, "--ttl-ms", ttl


def _lease(command: str, member: _Member, now: int) -> _Args:
    return (command, "--user-id", member["user_id"], "--session-id", member["session_id"],
            "--epoch", member["epoch"], "--now-ms", now)


def _publish(member: _Member, now: int, message: str, body: str | Path) -> _Args:
    return (*_lease("publish", member, now), "--client-msg-id", message,
            "--body-file" if isinstance(body, Path) else "--body", body)


def _resume(cursor: int = 0) -> _Args:
    return "resume", "--after-seq", cursor


def _presence(now: int) -> _Args:
    return "presence", "--now-ms", now


def _sweep(now: int) -> _Args:
    return "sweep", "--now-ms", now


def _event(member: _Member, seq: int, message: str, body: str) -> _Event:
    return {"user_id": member["user_id"], "session_id": member["session_id"],
            "seq": seq, "client_msg_id": message, "body": body}


def _seq(view: dict, message: str, check: str, expected: int | None = None) -> int:
    seq = view.get("seq")
    _require(type(seq) is int and 1 <= seq <= _SAFE and view.get("client_msg_id") == message,
             check, f"expected a positive integer sequence and client_msg_id {message!r}")
    if expected is not None:
        _require(seq == expected, check, f"expected sequence {expected}, got {seq}")
    return seq


def _member(view: dict, user: str, session: str, expiry: int, check: str,
            epoch: str | int | None = None) -> _Member:
    _require(_matches(view, {"user_id": user, "session_id": session, "expires_at_ms": expiry}),
             check, f"wrong identity or expiry for {(user, session)!r}; expected expiry {expiry}")
    actual = view.get("epoch")
    _require(isinstance(actual, str) and bool(actual), check, "expected a nonempty opaque epoch")
    if epoch is not None:
        _require(actual == epoch, check, "lease operation changed the epoch")
    return {"user_id": user, "session_id": session, "expires_at_ms": expiry, "epoch": actual}


def _members(view: dict, check: str) -> dict[tuple[str, str], _Member]:
    members = view.get("members")
    _require(isinstance(members, list), check, "expected members array")
    result = {}
    for member in members:
        _require(isinstance(member, dict), check, "expected member object")
        user, session, expiry = (member.get(k) for k in ("user_id", "session_id", "expires_at_ms"))
        _require(isinstance(user, str) and isinstance(session, str) and type(expiry) is int,
                 check, "invalid member identity or expiry")
        _require((user, session) not in result, check, f"duplicate member {(user, session)!r}")
        result[user, session] = _member(member, user, session, expiry, check)
    return result


def _expect_members(view: dict, expected: list[_Member], check: str) -> None:
    actual = _members(view, check)
    wanted = {(m["user_id"], m["session_id"]): m for m in expected}
    _require(actual == wanted, check, f"wrong live membership: expected {list(wanted)!r}, got {list(actual)!r}")


def _expect_history(view: dict, expected: list[_Event], check: str, *,
                    min_length: int | None = None) -> None:
    events = view.get("events")
    _require(isinstance(events, list), check, "expected events array")
    if min_length is None:
        _require(len(events) == len(expected), check, f"expected {len(expected)} events, got {len(events)}")
    else:
        _require(min_length <= len(events) <= len(expected), check,
                 f"expected a history prefix of length {min_length}..{len(expected)}, got {len(events)}")
    for actual, wanted in zip(events, expected):
        _require(isinstance(actual, dict) and _matches(actual, wanted), check,
                 f"event at sequence {wanted['seq']} differed (identity, ID, body or order)")


class _Hub:
    def __init__(self, ctx: ProgramServiceContext):
        self.ctx = ctx
        self.root = ctx.workdir / "Collaboration channels 雲"

    def argv(self, channel: str, action: _Args) -> list[str]:
        command, *flags = action
        return ["node", "--disable-warning=ExperimentalWarning", "cli.ts", "--data-dir", str(self.root),
                str(command), "--channel", channel, *map(str, flags)]

    def raw(self, channel: str, action: _Args, *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        return self.ctx.run_raw(self.argv(channel, action), cwd=self.ctx.candidate_dir, timeout=timeout)

    def call(self, channel: str, action: _Args, check: str, *, timeout: float | None = None) -> dict:
        try:
            result = self.raw(channel, action, timeout=timeout)
        except CandidateProgramError as exc:
            raise CandidateProgramError(f"{check}: {exc}") from exc
        return _ok(result, check, channel)

    def error(self, channel: str, action: _Args, check: str, code: str | None = "LEASE_INACTIVE") -> None:
        _error(self.raw(channel, action), check, code)

    def join(self, channel: str, user: str, session: str, now: int, ttl: int, check: str) -> _Member:
        return _member(self.call(channel, _join(user, session, now, ttl), check), user, session, now + ttl, check)

    def publish(self, channel: str, member: _Member, now: int, message: str, body: str | Path,
                expected: int, check: str, *, timeout: float | None = None) -> None:
        result = self.call(channel, _publish(member, now, message, body), check, timeout=timeout)
        _seq(result, message, check, expected)

    def presence(self, channel: str, now: int, expected: list[_Member], check: str) -> None:
        _expect_members(self.call(channel, _presence(now), check), expected, check)

    def history(self, channel: str, expected: list[_Event], check: str, cursor: int = 0) -> None:
        _expect_history(self.call(channel, _resume(cursor), check), [e for e in expected if e["seq"] > cursor], check)

    def sweep(self, channel: str, now: int, removed: int, check: str) -> None:
        result = self.call(channel, _sweep(now), check)
        _require(_matches(result, {"removed": removed}), check, f"expected exactly {removed} removals")

    def leave(self, channel: str, member: _Member, now: int, check: str, *, timeout: float | None = None) -> None:
        result = self.call(channel, _lease("leave", member, now), check, timeout=timeout)
        _require(_matches(result, {"user_id": member["user_id"], "session_id": member["session_id"], "left": True}),
                 check, "wrong leave receipt")

    @contextmanager
    def process(self, channel: str, action: _Args):
        proc = self.ctx.spawn(self.argv(channel, action), cwd=self.ctx.candidate_dir)
        try:
            yield proc
        finally:
            if proc.poll() is None:
                self.ctx.sigkill(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()


def _wait_marker(ctx: ProgramServiceContext, proc: subprocess.Popen[str], phase: str, check: str) -> dict:
    end = time.monotonic() + min(8.0, ctx.remaining())
    stderr = bytearray()
    last_line = b""
    with selectors.DefaultSelector() as selector:
        for stream in (proc.stdout, proc.stderr):
            selector.register(stream, selectors.EVENT_READ)
        while selector.get_map():
            wait = min(ctx.remaining(), end - time.monotonic())
            _require(wait > 0, check, f"timed out waiting for {phase} marker")
            for key, _ in selector.select(wait):
                chunk = os.read(key.fd, 4096)
                if not chunk:
                    selector.unregister(key.fileobj)
                if key.fileobj is proc.stdout:
                    _require(not chunk.strip(), check, "printed stdout receipt before debug reply")
                    continue
                stderr.extend(chunk)
                while b"\n" in stderr:
                    line, _, stderr = stderr.partition(b"\n")
                    last_line = bytes(line[-350:])
                    try:
                        marker = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(marker, dict) or marker.get("event") != "commit_pause":
                        continue
                    _require(marker.get("phase") == phase, check,
                             f"expected commit_pause marker for {phase}, got {marker.get('phase')!r}")
                    _require(proc.poll() is None, check, "process exited at debug marker")
                    return {"event": "commit_pause", "phase": phase}
                _require(len(stderr) <= 65536, check, "debug marker line too long")
    raise CandidateProgramError(f"{check}: process ended without {phase} marker: {bytes(stderr[-350:]) or last_line!r}")


def _finish(ctx: ProgramServiceContext, proc: subprocess.Popen[str], check: str,
            timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    remaining = ctx.remaining()
    try:
        stdout, stderr = proc.communicate(timeout=remaining if timeout is None else min(remaining, timeout))
    except subprocess.TimeoutExpired as exc:
        ctx.remaining()
        raise CandidateProgramError(f"{check}: process did not finish") from exc
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


class _LivePresenceChannelHub:
    name = "live_presence_channel_hub"
    max_in_flight = 8
    crash_scenarios = ("before_commit_publish", "before_commit_leave", "after_commit_publish", "after_commit_join")

    def functional(self, ctx: ProgramServiceContext) -> None:
        hub = _Hub(ctx)
        room, neighbor = "__proto__", "設計 / Café 🍃"
        user, session, sid = "toString", "constructor", "__proto__"
        hub.presence(room, 1000, [], "empty_channel")
        hub.history(room, [], "empty_channel")
        original = hub.join(room, user, session, 1000, 40, "initial_join")
        sibling = hub.join(room, user, "窓 2", 1000, 340, "distinct_session")
        other_user = hub.join(room, "constructor", session, 1000, 340, "distinct_user")
        # The same room/user/session and message-ID coordinates must be exact keys,
        # not JS prototype properties or delimiter/prefix matches.
        across = hub.join(neighbor, user, session, 1000, 40, "channel_isolation")
        hub.presence(room, 1000, [original, sibling, other_user], "initial_presence")
        hub.presence(neighbor, 1000, [across], "channel_isolation")
        body = "Équipe 🌍\r\n  旅程 with two spaces  \n"
        source = ctx.workdir / "Copied meeting text.txt"
        source.write_bytes(body.encode("utf-8"))
        hub.publish(room, original, 1002, sid, source, 1, "body_file_publish")
        history = [_event(original, 1, sid, body)]
        hub.history(room, history, "body_file_publish")
        ctx.checkpoint("initial_presence_and_publish")

        beat = hub.call(room, _lease("heartbeat", original, 1010), "heartbeat_original_ttl")
        extended = _member(beat, user, session, 1050, "heartbeat_original_ttl", original["epoch"])
        beat = hub.call(room, _lease("heartbeat", original, 1006), "heartbeat_no_shortening")
        _member(beat, user, session, 1050, "heartbeat_no_shortening", original["epoch"])
        hub.presence(room, 1049, [extended, sibling, other_user], "ttl_last_live_ms")
        hub.presence(room, 1050, [sibling, other_user], "ttl_exclusive_boundary")
        hub.presence(room, 1049, [extended, sibling, other_user], "presence_nonmutating")
        hub.error(room, _lease("heartbeat", original, 1050), "expired_heartbeat_fence")
        hub.error(room, _lease("leave", original, 1050), "expired_leave_fence")
        hub.error(room, _publish(original, 1050, "new-while-expired", "late send"), "expired_publish_fence")
        hub.error(room, _publish(original, 1050, sid, body), "expired_publish_replay_fence")
        hub.history(room, history, "expiry_preserves_history")
        hub.sweep(room, 1050, 1, "sweep_expired_only")
        hub.sweep(room, 1050, 0, "sweep_idempotent")
        hub.presence(room, 1049, [sibling, other_user], "sweep_expired_only")
        hub.sweep(neighbor, 1050, 1, "sweep_channel_isolation")
        ctx.checkpoint("ttl_and_sweep")

        current = hub.join(room, user, session, 1060, 70, "fresh_epoch_after_sweep")
        _require(current["epoch"] != original["epoch"], "fresh_epoch_after_sweep", "reused swept epoch")
        newer = hub.join(room, user, session, 1061, 90, "fresh_join_epoch")
        _require(newer["epoch"] not in {current["epoch"], original["epoch"]}, "fresh_join_epoch", "reused epoch")
        hub.error(room, _lease("heartbeat", current, 1062), "stale_heartbeat_fence")
        hub.error(room, _lease("leave", current, 1062), "stale_leave_fence")
        hub.error(room, _publish(current, 1062, "new-from-stale", "queued"), "stale_publish_fence")
        hub.error(room, _publish(current, 1062, sid, body), "stale_publish_replay_fence")
        hub.error(room, _publish(current, 1062, sid, "conflicting stale body"), "stale_publish_conflict_fence")
        hub.presence(room, 1062, [newer, sibling, other_user], "stale_fence_preserves_members")
        hub.history(room, history, "stale_fence_preserves_history")
        ctx.checkpoint("replacement_epoch_fences")

        hub.publish(room, newer, 1063, sid, body, 1, "dedup_across_sweep_and_rejoin")
        hub.publish(room, sibling, 1063, sid, body, 1, "dedup_across_sessions")
        hub.error(room, _publish(sibling, 1063, sid, body + "!"), "dedup_conflict", "MSG_ID_CONFLICT")
        hub.publish(room, other_user, 1063, sid, "", 2, "dedup_user_scope")
        history.append(_event(other_user, 2, sid, ""))
        across = hub.join(neighbor, user, session, 1063, 70, "dedup_channel_scope")
        hub.publish(neighbor, across, 1063, sid, "separate room", 1, "dedup_channel_scope")
        neighbor_history = [_event(across, 1, sid, "separate room")]
        hub.publish(room, sibling, 1063, "new position", "same user, new ID", 3, "new_message_sequence")
        history.append(_event(sibling, 3, "new position", "same user, new ID"))
        hub.publish(room, newer, 1063, sid, body, 1, "replay_old_sequence")
        hub.history(room, history, "dedup_preserves_history")
        hub.history(neighbor, neighbor_history, "dedup_channel_scope")
        ctx.checkpoint("scoped_dedup_and_receipts")

        hub.leave(room, newer, 1064, "leave_exact_session")
        hub.presence(room, 1064, [sibling, other_user], "leave_exact_session")
        hub.error(room, _lease("heartbeat", newer, 1064), "missing_heartbeat_fence")
        hub.error(room, _lease("leave", newer, 1064), "missing_leave_fence")
        hub.error(room, _publish(newer, 1064, "absent", "never"), "missing_publish_fence")
        hub.error(room, _publish(newer, 1064, sid, body), "missing_publish_replay_fence")
        hub.error(neighbor, _lease("heartbeat", sibling, 1064), "lease_channel_scope")
        again = hub.join(room, user, session, 1065, 200, "fresh_epoch_after_leave")
        _require(again["epoch"] not in {newer["epoch"], current["epoch"], original["epoch"]},
                 "fresh_epoch_after_leave", "reused a prior epoch")
        hub.error(room, _publish(newer, 1065, sid, body), "left_epoch_replay_fence")
        hub.publish(room, again, 1065, sid, body, 1, "dedup_across_leave_and_restart")
        # Each resume is a fresh process opening the same data directory.
        for cursor in (0, 1, 2, 3, 10, _SAFE):
            hub.history(room, history, "resume_cursor", cursor)
        hub.history(neighbor, neighbor_history, "restart_isolation")
        ctx.checkpoint("leave_and_restart_resume")

        self._arguments(hub, room, again)
        hub.presence(room, 1065, [again, sibling, other_user], "errors_preserve_members")
        hub.history(room, history, "errors_preserve_history")
        ctx.checkpoint("bad_args_and_io_errors")

        # Default time must be wall time, not a process-local clock or zero.
        clock_room = "wall clock"
        ttl = 120_000
        before = time.time_ns() // 1_000_000
        view = hub.call(clock_room, ("join", *_who("clock user", " "), "--ttl-ms", ttl), "default_now")
        after = time.time_ns() // 1_000_000
        expiry = view.get("expires_at_ms")
        _require(type(expiry) is int and min(before, after) - 1000 <= expiry - ttl <= max(before, after) + 1000,
                 "default_now", "expiry does not use the current wall clock")
        clock = _member(view, "clock user", " ", expiry, "default_now")
        _expect_members(hub.call(clock_room, ("presence",), "default_now"), [clock], "default_now")
        ctx.checkpoint("default_wall_clock")

    @staticmethod
    def _arguments(hub: _Hub, room: str, member: _Member) -> None:
        leased = _lease("publish", member, 1065)
        cases = (
            (room, ("unknown-command",), "bad_command"),
            ("", _presence(0), "bad_empty_channel"),
            (room, _join("", "session", 1065, 100), "bad_empty_user"),
            (room, _join("user", "", 1065, 100), "bad_empty_session"),
            (room, _join("user", "session", 1065, 0), "bad_zero_ttl"),
            (room, (*_join("user", "session", 1065, 1)[:-1], "1.5"), "bad_fractional_ttl"),
            (room, _join("user", "session", 0, _SAFE + 1), "bad_unsafe_ttl"),
            (room, _presence(-1), "bad_negative_now"),
            (room, _presence(_SAFE + 1), "bad_unsafe_now"),
            (room, _resume(-1), "bad_negative_cursor"),
            (room, _resume(_SAFE + 1), "bad_unsafe_cursor"),
            (room, ("heartbeat", "--user-id", member["user_id"], "--session-id", member["session_id"]), "bad_missing_epoch"),
            (room, _lease("leave", {**member, "epoch": ""}, 1065), "bad_empty_epoch"),
            (room, _publish(member, 1065, "", "x"), "bad_empty_message_id"),
            (room, (*leased, "--client-msg-id", "bad-body"), "bad_missing_body"),
            (room, (*leased, "--client-msg-id", "bad-body", "--body", "x", "--body-file", "x"), "bad_both_bodies"),
            (room, ("resume", "--after-seq"), "bad_unpaired_flag"),
        )
        for channel, args, check in cases:
            hub.error(channel, args, check, "BAD_ARGS")
        hub.error(room, _publish(member, 1065, "file-missing", hub.ctx.workdir / "missing.txt"), "body_file_io_error", None)

    def _wave(self, hub: _Hub, *actions: tuple[str, _Args]) -> list[subprocess.CompletedProcess[str]]:
        return _command_wave(
            hub, actions, workers=self.max_in_flight, width=len(actions), cancel_pending_on_error=True,
        )

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        hub = _Hub(ctx)
        room, neighbor = "burst/共有", "burst/共有 — nearby"
        now, ttl = 5000, 3000
        # First access to the data directory itself is concurrent (no warmup).
        ids = [("__proto__", "pane 0"), ("__proto__", "pane 1"), ("constructor", "pane 0"),
               ("Róisín", "pane 3"), ("Mina", "pane 4"), ("趙", "pane 5"),
               ("Jo", "pane 6"), ("Dara", "pane 7")]
        check = "first_access_join_race"
        outcomes = self._wave(hub, *((room, _join(user, session, now, ttl)) for user, session in ids))
        members = [_member(_ok(result, check, room), user, session, now + ttl, check)
                   for result, (user, session) in zip(outcomes, ids, strict=True)]
        hub.presence(room, now, members, check)
        ctx.checkpoint(check)
        nearby = hub.join(neighbor, *ids[0], now, ttl, "concurrent_channel_isolation")
        hub.publish(neighbor, nearby, now, "first", "neighbor's baseline", 1, "concurrent_channel_isolation")
        neighbor_history = [_event(nearby, 1, "first", "neighbor's baseline")]

        history: list[_Event] = []
        check = "publish_wave_history"
        for wave in range(2):
            inputs = []
            for i, member in enumerate(members[:6]):
                mid = f"burst {wave} • {i}"
                body = f"exact payload for {mid}\r\n" + (f"{i}:旅程 " * 1600) + "  \n"
                source = ctx.workdir / f"burst body {wave}-{i}.txt"
                source.write_bytes(body.encode("utf-8"))
                inputs.append((member, mid, body, source))
            *writes, full, suffix = self._wave(hub, *((room, _publish(member, now, mid, source))
                                                     for member, mid, _, source in inputs),
                                               (room, _resume()), (room, _resume(len(history))))
            prior = len(history)
            additions = []
            for result, (member, mid, body, _) in zip(writes, inputs, strict=True):
                seq = _seq(_ok(result, check, room), mid, check)
                additions.append(_event(member, seq, mid, body))
            additions.sort(key=lambda event: event["seq"])
            _require([e["seq"] for e in additions] == list(range(prior + 1, prior + 7)), check,
                     "acknowledged publish sequences overlapped or left gaps")
            history.extend(additions)
            _expect_history(_ok(full, check, room), history, check, min_length=prior)
            _expect_history(_ok(suffix, check, room), additions, check, min_length=0)
            hub.history(room, history, check)
        hub.presence(room, now, members, check)
        hub.history(neighbor, neighbor_history, "concurrent_channel_isolation")
        ctx.checkpoint(check)

        check = "duplicate_retry_race"
        same, conflict = "__proto__", "toString"
        a, b, c = members[:3]
        racers = ((a, same, "one shared body"), (b, same, "one shared body"), (a, same, "one shared body"),
                  (a, conflict, "version A"), (b, conflict, "version B"), (c, same, "another user's body"))
        *replies, near1, near2 = self._wave(hub, *((room, _publish(m, now, mid, text)) for m, mid, text in racers),
                                          (neighbor, _publish(nearby, now, same, "another channel")),
                                          (neighbor, _publish(nearby, now, same, "another channel")))
        replay_seqs = [_seq(_ok(reply, check, room), same, check) for reply in replies[:3]]
        _require(len(set(replay_seqs)) == 1, check, "same user's simultaneous retries spent multiple positions")
        winners = [i for i in (3, 4) if replies[i].returncode == 0]
        _require(len(winners) == 1, check, "two different bodies for one ID must have exactly one winner")
        winner = winners[0]
        loser = 4 if winner == 3 else 3
        _error(replies[loser], check, "MSG_ID_CONFLICT")
        winning_seq = _seq(_ok(replies[winner], check, room), conflict, check)
        other_seq = _seq(_ok(replies[5], check, room), same, check)
        new_seq = sorted((replay_seqs[0], winning_seq, other_seq))
        _require(new_seq == list(range(len(history) + 1, len(history) + 4)), check, "expected just three new positions")
        published = hub.call(room, _resume(len(history)), check)
        expected = (_event(a, replay_seqs[0], same, "one shared body"), _event(b, replay_seqs[0], same, "one shared body"))
        winning_member, _, winning_body = racers[winner]
        other_events = [_event(winning_member, winning_seq, conflict, winning_body),
                        _event(c, other_seq, same, "another user's body")]
        # Only the session that first saved the common body is nondeterministic.
        events = published.get("events")
        _require(isinstance(events, list) and len(events) == 3, check, "expected exactly three saved events")
        common = events[new_seq.index(replay_seqs[0])]
        _require(isinstance(common, dict) and any(_matches(common, e) for e in expected), check,
                 "replayed position doesn't contain an original publishing session")
        history.extend(sorted([*other_events, next(e for e in expected if _matches(common, e))], key=lambda e: e["seq"]))
        hub.history(room, history, check)
        for result in near1, near2:
            _seq(_ok(result, check, neighbor), same, check, 2)
        neighbor_history.append(_event(nearby, 2, same, "another channel"))
        hub.history(neighbor, neighbor_history, "concurrent_channel_isolation")
        ctx.checkpoint(check)

        check = "contested_join_race"
        renewals = self._wave(hub, *((room, _join(*ids[0], now + 2, ttl)) for _ in range(6)),
                             (room, _join("Mina", "extra pane", now + 2, ttl)),
                             (room, _join("guest", "pane 0", now + 2, ttl)))
        contested = [_member(_ok(reply, check, room), *ids[0], now + ttl + 2, check) for reply in renewals[:6]]
        _require(len({a["epoch"], *(m["epoch"] for m in contested)}) == 7, check,
                 "overlapping replacements reused a lease epoch")
        fresh = [_member(_ok(reply, check, room), user, session, now + ttl + 2, check)
                 for reply, (user, session) in zip(renewals[6:], (("Mina", "extra pane"), ("guest", "pane 0")), strict=True)]
        visible = _members(hub.call(room, _presence(now + 2), check), check).get(ids[0])
        _require(visible in contested, check, "current lease is not an acknowledged replacement")
        members = [visible, *members[1:], *fresh]
        hub.presence(room, now + 2, members, check)
        for old in [a, *(m for m in contested if m != visible)]:
            hub.error(room, _lease("leave", old, now + 2), check)
        hub.publish(room, visible, now + 2, same, "one shared body", replay_seqs[0], check)
        hub.presence(room, now + 2, members, check)
        ctx.checkpoint(check)

        check = "heartbeat_sweep_race"
        transient = hub.join(room, "guest", "short pane", now, 10, check)
        erased = hub.join(room, "Mina", "expiring pane", now, 5, check)
        expires_nearby = hub.join(neighbor, "Mina", "expiring pane", now, 5, check)
        actions = ((room, _lease("heartbeat", visible, now + 4)), (room, _lease("heartbeat", visible, now + 7)),
                   (room, _lease("heartbeat", b, now + 6)), (room, _lease("heartbeat", transient, now + 8)),
                   (room, _sweep(now + 10)), (room, _lease("heartbeat", erased, now + 5)),
                   (room, _presence(now + 10)), (neighbor, _presence(now + 10)))
        r0, r1, distinct, racing, swept, expired, observer, near_view = self._wave(hub, *actions)
        higher = _member(_ok(r1, check, room), *ids[0], now + ttl + 7, check, visible["epoch"])
        first_expiry = _ok(r0, check, room).get("expires_at_ms")
        _require(type(first_expiry) is int and first_expiry in {now + ttl + 4, now + ttl + 7}, check,
                 "contested heartbeat shortened or miscomputed expiry")
        _member(_ok(r0, check, room), *ids[0], first_expiry, check, visible["epoch"])
        extended_b = _member(_ok(distinct, check, room), *ids[1], now + ttl + 6, check, b["epoch"])
        _error(expired, check, "LEASE_INACTIVE")
        if racing.returncode == 0:
            transient_after = _member(_ok(racing, check, room), "guest", "short pane", now + 18, check, transient["epoch"])
            transient_members = [transient_after]
        else:
            _error(racing, check, "LEASE_INACTIVE")
            transient_members = []
        _require(_matches(_ok(swept, check, room), {"removed": 2 - len(transient_members)}), check,
                 "heartbeat and sweep replies do not describe any serial order")
        # The concurrent snapshot can occur before some extensions but cannot
        # contain a torn lease, an expired member, or a different room's data.
        observed = _members(_ok(observer, check, room), check)
        for index, options in ((0, [visible, {**higher, "expires_at_ms": first_expiry}, higher]), (1, [b, extended_b])):
            identity = ids[index]
            _require(observed.pop(identity, None) in options, check, f"inconsistent heartbeat snapshot for {identity!r}")
        if transient_members and ("guest", "short pane") in observed:
            _require(observed.pop(("guest", "short pane")) == transient_members[0], check, "torn short lease in presence")
        _require(observed == {(m["user_id"], m["session_id"]): m for m in members[2:]}, check, "unrelated members changed in snapshot")
        members = [higher, extended_b, *members[2:], *transient_members]
        hub.presence(room, now + 10, members, check)
        hub.presence(room, now + 1, members, check)  # Expired removals are physical, not just hidden by now.
        _expect_members(_ok(near_view, check, neighbor), [nearby], check)
        hub.presence(neighbor, now + 1, [nearby, expires_nearby], "concurrent_channel_isolation")
        hub.history(room, history, check)
        ctx.checkpoint(check)
        self._isolation(hub, (room, higher, history), (neighbor, nearby, neighbor_history), now + 11)
        hub.presence(room, now + 11, members, "cross_channel_progress")
        hub.presence(neighbor, now + 11, [nearby], "cross_channel_progress")
        ctx.checkpoint("cross_channel_progress")

    @staticmethod
    def _isolation(hub: _Hub, primary: tuple[str, _Member, list[_Event]],
                   other: tuple[str, _Member, list[_Event]], now: int) -> None:
        room, member, history = primary
        neighbor, nearby, neighbor_history = other
        frozen, queued, independent = "paused write", "queued behind writer", "independent progress"
        check = "cross_channel_progress"
        pause = 5000  # Long enough to expose premature lock expiry, without timing an ordinary race.
        action = (*_publish(member, now, frozen, frozen), "--debug-pause-ms", pause)
        with hub.process(room, action) as held:
            marker = _wait_marker(hub.ctx, held, "before_commit", check)
            with hub.process(room, _publish(member, now, queued, queued)) as pending:
                # A write, not just an unlocked read, must cross the channel boundary.
                result = hub.call(neighbor, _publish(nearby, now, independent, independent), check, timeout=4.0)
                _seq(result, independent, check, len(neighbor_history) + 1)
                _require(held.poll() is None, check, "other channel did not finish while this writer was paused")
                _require(pending.poll() is None, "paused_publish_serialization",
                         "same-channel publisher finished before the paused writer")
                neighbor_history.append(_event(nearby, len(neighbor_history) + 1, independent, independent))
                ready = _finish(hub.ctx, held, "paused_publish_serialization")
                followed = _finish(hub.ctx, pending, "paused_publish_serialization")
        ordered = "paused_publish_serialization"
        for mid, result, debug in ((frozen, ready, True), (queued, followed, False)):
            seq = _seq(_ok(result, ordered, room, debug=debug), mid, ordered, len(history) + 1)
            history.append(_event(member, seq, mid, mid))
        hub.history(room, history, ordered)
        hub.history(neighbor, neighbor_history, check)
        hub.ctx.details["isolation_probe"] = {**marker, "pause_ms": pause, "neighbor_completed_while_paused": True}
        hub.ctx.checkpoint(ordered)

    @staticmethod
    def _interrupt(hub: _Hub, scenario: str, phase: str, channel: str, action: _Args) -> None:
        check = scenario + "_sigkill"
        pause = 15_000  # We kill on the marker, never wait for this duration.
        args = (*action, "--debug-pause-ms", pause, "--debug-phase", phase)
        with hub.process(channel, args) as proc:
            marker = _wait_marker(hub.ctx, proc, phase, check)
            was_alive = hub.ctx.sigkill(proc)
            result = _finish(hub.ctx, proc, check, timeout=2.0)
        _require(was_alive and result.returncode == -signal.SIGKILL, check,
                 f"expected a live process reaped by SIGKILL, got {result.returncode}")
        _require(not result.stdout.strip(), check, "interrupted mutation returned a stdout receipt")
        hub.ctx.details.setdefault("interruptions", {})[scenario] = {
            **marker, "signal": "SIGKILL", "returncode": result.returncode, "stdout_empty": not result.stdout.strip(),
            "command": action[0], "channel": channel, "pause_ms": pause,
        }

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        hub = _Hub(ctx)
        room, neighbor = "meeting room 📝", "parked room 💤"
        now, ttl = 9000, 2000
        user, session = "Léa", "editor pane"
        active = hub.join(room, user, session, now, ttl, "crash_acknowledged_baseline")
        sibling = hub.join(room, user, "viewer pane", now, ttl, "crash_acknowledged_baseline")
        nearby = hub.join(neighbor, user, session, now, ttl, "crash_acknowledged_baseline")
        body = "Already acknowledged café\r\n  Three lines.\n  "
        stable = "Unrelated room’s acknowledged text"
        hub.publish(room, active, now, "baseline", body, 1, "crash_acknowledged_baseline")
        hub.publish(neighbor, nearby, now, "baseline", stable, 1, "crash_acknowledged_baseline")
        history = [_event(active, 1, "baseline", body)]
        neighbor_history = [_event(nearby, 1, "baseline", stable)]

        def verify(check: str, at: int) -> None:
            # Resume first: none of the validation calls may mask an interrupted
            # event by retrying it before inspecting the recovered state.
            hub.history(room, history, check)
            hub.presence(room, at, [active, sibling], check)
            hub.history(neighbor, neighbor_history, check)
            hub.presence(neighbor, at, [nearby], check)

        def replay_confirmed(check: str, at: int) -> None:
            for event in history:
                hub.publish(room, sibling, at, event["client_msg_id"], event["body"], event["seq"], check,
                            timeout=_RECOVERY_HORIZON)
            hub.publish(neighbor, nearby, at, "baseline", stable, 1, check)
            verify(check, at)

        verify("crash_acknowledged_baseline", now)
        scenario = "before_commit_publish"
        path = ctx.workdir / "Interrupted copied text.txt"
        pending = "Uncommitted file 🌗\r\n" + ("Data windows must not tear. \n" * 1536)
        path.write_bytes(pending.encode("utf-8"))
        self._interrupt(hub, scenario, "before_commit", room, _publish(active, now + 1, "interrupted", path))
        verify(scenario + "_visibility", now + 1)
        replay_confirmed(scenario + "_acknowledged_receipts", now + 1)
        successful = "Replacement retry body — after the pre-commit kill"
        hub.publish(room, active, now + 1, "interrupted", successful, 2, scenario + "_retry",
                    timeout=_RECOVERY_HORIZON)
        history.append(_event(active, 2, "interrupted", successful))
        hub.error(room, _publish(active, now + 1, "interrupted", path), scenario + "_dedup", "MSG_ID_CONFLICT")
        verify(scenario + "_retry", now + 1)
        ctx.checkpoint(scenario)

        scenario = "before_commit_leave"
        self._interrupt(hub, scenario, "before_commit", room, _lease("leave", active, now + 2))
        verify(scenario + "_visibility", now + 2)
        replay_confirmed(scenario + "_acknowledged_receipts", now + 2)
        hub.leave(room, active, now + 2, scenario + "_retry", timeout=_RECOVERY_HORIZON)
        hub.presence(room, now + 2, [sibling], scenario + "_retry")
        hub.error(room, _publish(active, now + 2, "baseline", body), scenario + "_fence")
        previous = active
        active = hub.join(room, user, session, now + 2, ttl, scenario + "_rejoin")
        _require(active["epoch"] != previous["epoch"], scenario + "_rejoin", "post-leave join reused an epoch")
        verify(scenario + "_rejoin", now + 2)
        ctx.checkpoint(scenario)

        scenario = "after_commit_publish"
        committed = pending + "lost receipt, not lost data.\n"
        path.write_bytes(committed.encode("utf-8"))
        self._interrupt(hub, scenario, "after_commit", room, _publish(active, now + 3, "lost-reply", path))
        history.append(_event(active, 3, "lost-reply", committed))
        verify(scenario + "_visibility", now + 3)
        replay_confirmed(scenario + "_acknowledged_receipts", now + 3)
        hub.publish(room, active, now + 3, "lost-reply", path, 3, scenario + "_retry")
        hub.error(room, _publish(sibling, now + 3, "lost-reply", "body changed"), scenario + "_dedup", "MSG_ID_CONFLICT")
        verify(scenario + "_retry", now + 3)
        ctx.checkpoint(scenario)

        scenario = "after_commit_join"
        self._interrupt(hub, scenario, "after_commit", room, _join(user, session, now + 4, ttl + 100))
        check = scenario + "_visibility"
        prior = active
        visible = _members(hub.call(room, _presence(now + 4), check), check).get((user, session))
        _require(visible is not None, check, "committed replacement is missing")
        active = _member(visible, user, session, now + 4 + ttl + 100, check)
        _require(active["epoch"] not in {prior["epoch"], previous["epoch"]}, check, "replacement reused an epoch")
        verify(check, now + 4)
        replay_confirmed(scenario + "_acknowledged_receipts", now + 4)
        hub.error(room, _lease("heartbeat", prior, now + 4), scenario + "_fence")
        hub.error(room, _lease("leave", prior, now + 4), scenario + "_fence")
        hub.error(room, _publish(prior, now + 4, "lost-reply", committed), scenario + "_fence")
        hub.publish(room, active, now + 4, "lost-reply", committed, 3, scenario + "_recovered_replay")
        hub.publish(room, active, now + 4, "new progress", "new progress", 4, scenario + "_new_progress",
                    timeout=_RECOVERY_HORIZON)
        history.append(_event(active, 4, "new progress", "new progress"))
        verify(scenario + "_new_progress", now + 4)
        ctx.checkpoint(scenario)


register_program_service(_LivePresenceChannelHub())
