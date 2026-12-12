"""Process-level checks for time slots, lease fences, and durable cron history.

The supervisor's public CLI is the only store interface used here. Real time
coordinates the documented pause hook; all scheduling and lease time is virtual.
"""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import time
from contextlib import ExitStack, contextmanager
from itertools import product

from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext

from . import register_program_service

_MAX_INT64 = (1 << 63) - 1
_OK = {"ok": True}
_MARKER = b"debug-pause"
_RACE_PAUSE_MS = 2000
_CRASH_PAUSE_MS = 10000


def _require(condition, check, explanation):
    if not condition:
        raise CandidateProgramError(f"{check}: {explanation}")


def _matches(value, expected):
    # A bool or an integral float is not an integer JSON field.
    if type(value) is not type(expected):
        return False
    if isinstance(expected, dict):
        return value.keys() == expected.keys() and all(_matches(value[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return len(value) == len(expected) and all(_matches(v, e) for v, e in zip(value, expected))
    return value == expected


def _same(value, expected, check):
    _require(_matches(value, expected), check, f"expected {expected!r}, got {value!r}")


def _one_of(value, alternatives, check):
    _require(any(_matches(value, expected) for expected in alternatives), check,
             f"snapshot is not any whole serial view: {value!r}")


def _json(result, check):
    _require(result.returncode == 0, check,
             f"{result.args[1]} exited {result.returncode}: {result.stderr[-800:]}")
    try:
        return json.loads(result.stdout)
    except (ValueError, RecursionError) as exc:
        raise CandidateProgramError(f"{check}: expected one JSON value on stdout: {result.stdout[:300]!r}") from exc


def _rejected(result, check):
    _require(result.returncode > 0, check, f"{result.args[1]} should be rejected; got rc={result.returncode}, "
             f"stdout={result.stdout[:300]!r}")
    _require(bool(result.stderr.strip()), check, f"{result.args[1]} rejected without a diagnostic on stderr")


def _run(slot, status="pending", worker="", token=0, until=0):
    return {"run_id": slot, "status": status, "worker": worker, "token": token, "lease_until_ms": until}


def _pending(*slots):
    return [_run(slot) for slot in slots]


def _view(job, interval, ttl, forbid, runs):
    return {"job_id": job, "interval_ms": interval, "lease_ttl_ms": ttl, "forbid_overlap": forbid, "runs": runs}


def _grant(value, slot, worker, until, check, *, after=0):
    token = value.get("token") if isinstance(value, dict) else None
    _require(type(token) is int and after < token <= _MAX_INT64, check,
             f"grant must carry a strictly newer positive fencing token; previous={after}, got {token!r}")
    _same(value, _run(slot, "leased", worker, token, until), check)
    return value


def _register(job, now, interval, ttl, *, forbid=None):
    args = ("register", "--job-id", job, "--now-ms", now, "--interval-ms", interval, "--lease-ttl-ms", ttl)
    return args if forbid is None else (*args, f"--forbid-overlap={str(forbid).lower()}")


def _tick(now):
    return ("tick", "--now-ms", now)


def _lease(command, job, slot, worker, now, *, token=None):
    args = (command, "--job-id", job, "--run-id", slot, "--worker", worker, "--now-ms", now)
    return args if token is None else (*args, "--token", token)


def _report(command, job, lease, now, *, worker=None, token=None):
    return _lease(command, job, lease["run_id"], lease["worker"] if worker is None else worker, now,
                  token=lease["token"] if token is None else token)


def _inspect(job):
    return ("inspect", "--job-id", job)


class _Store:
    def __init__(self, ctx: ProgramServiceContext, label: str):
        self.ctx = ctx
        self.bin = ctx.build_go_binary()
        self.state = ctx.workdir / label / "cron state"

    def argv(self, action):
        command, *flags = action
        return [str(self.bin), command, "--state", str(self.state), *map(str, flags)]

    def raw(self, action, check):
        try:
            return self.ctx.run_raw(self.argv(action), timeout=10)
        except CandidateProgramError as exc:
            raise CandidateProgramError(f"{check}: {exc}") from exc

    def call(self, action, check):
        return _json(self.raw(action, check), check)

    def expect(self, action, expected, check):
        _same(self.call(action, check), expected, check)

    def reject(self, action, check):
        _rejected(self.raw(action, check), check)

    @contextmanager
    def process(self, action):
        proc = self.ctx.spawn(self.argv(action))
        try:
            yield proc
        finally:
            # Reap/unregister even already-settled children; remaining children
            # are killed as a group if any invariant fails during the wave.
            self.ctx.sigkill(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()

    def wait_marker(self, proc, check):
        """Wait for a complete marker line, without blocking on a partial read."""
        limit = time.monotonic() + min(8.0, self.ctx.remaining())
        observed = b""
        with selectors.DefaultSelector() as sel:
            for stream in (proc.stdout, proc.stderr):
                sel.register(stream, selectors.EVENT_READ)
            while sel.get_map():
                delay = min(self.ctx.remaining(), limit - time.monotonic())
                _require(delay > 0, check, "debug marker did not arrive")
                for key, _ in sel.select(delay):
                    chunk = os.read(key.fd, 4096)
                    if not chunk:
                        sel.unregister(key.fileobj)
                        continue
                    if key.fileobj is proc.stdout:
                        _require(not chunk.strip(), check, "stdout receipt before publication")
                        continue
                    observed += chunk
                    _require(len(observed) <= 65536, check, "excessive stderr before debug marker")
                    if _MARKER in observed.split(b"\n")[:-1]:
                        _require(proc.poll() is None, check, "process exited instead of pausing at debug marker")
                        return observed
        raise CandidateProgramError(f"{check}: process ended without a debug marker: {observed[-500:]!r}")

    def finish(self, proc, check, marker_prefix=None):
        try:
            stdout, stderr = proc.communicate(timeout=min(self.ctx.remaining(), 10.0))
        except subprocess.TimeoutExpired as exc:
            self.ctx.remaining()
            raise CandidateProgramError(f"{check}: process did not finish") from exc
        if marker_prefix is not None:
            stderr = marker_prefix.decode("utf-8", errors="replace") + stderr
            _require(stderr.split("\n").count(_MARKER.decode()) == 1, check, "debug marker must appear exactly once")
        return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)

    def wave(self, paused, actions, check):
        """Start all competing CLI processes inside a real prepared-write window."""
        with ExitStack() as stack:
            first = stack.enter_context(self.process((*paused, "--debug-pause-ms", _RACE_PAUSE_MS)))
            marker = self.wait_marker(first, check)
            others = [stack.enter_context(self.process(action)) for action in actions]
            _require(first.poll() is None, check, "paused write did not overlap the contender launches")
            return [self.finish(first, check, marker), *(self.finish(p, check) for p in others)]

    def interrupt(self, scenario, action):
        check = f"{scenario} debug window"
        with self.process((*action, "--debug-pause-ms", _CRASH_PAUSE_MS)) as proc:
            marker = self.wait_marker(proc, check)
            _require(self.ctx.sigkill(proc) and proc.returncode == -signal.SIGKILL, check,
                     "did not interrupt a live process with a genuine SIGKILL")
            result = self.finish(proc, check, marker)
            _require(not result.stdout.strip(), check, "interrupted unpublished mutation reported success")
        evidence = {"command": action[0], "marker": "debug-pause", "signal": "SIGKILL", "returncode": result.returncode}
        self.ctx.details["interruptions"][scenario] = evidence
        self.ctx.details["real_sigkill_count"] += 1


class _FencedCronSupervisor:
    name = "fenced_cron_supervisor"
    max_in_flight = 12
    crash_scenarios = ("tick_publication", "acquire_takeover", "complete_publication", "heartbeat_publication")

    def functional(self, ctx: ProgramServiceContext) -> None:
        s = _Store(ctx, "functional")
        main, side, worker = "./nightly/β team", "nightly β backup", "worker / β on call"
        main_view = lambda runs: _view(main, 10, 8, True, runs)
        side_view = lambda runs: _view(side, 20, 14, False, runs)
        check = "registration and due slots"
        s.reject(("tick",), "explicit virtual time")
        s.expect(_tick(0), {"created": 0}, check)
        s.expect(_register(main, 5, 10, 8), _OK, check)
        s.expect(_register(side, 8, 20, 14, forbid=False), _OK, check)
        s.expect(_inspect(main), main_view([]), check)
        s.expect(_inspect(side), side_view([]), check)
        s.expect(_register(main, 14, 10, 8, forbid=True), _OK, check)
        s.expect(_tick(14), {"created": 0}, check)
        s.expect(_tick(15), {"created": 1}, check)
        s.expect(_tick(38), {"created": 3}, check)
        s.expect(_tick(38), {"created": 0}, check)
        s.expect(_register(main, 39, 10, 8), _OK, check)
        s.expect(_inspect(main), main_view(_pending(15, 25, 35)), check)
        s.expect(_inspect(side), side_view(_pending(28)), check)
        ctx.checkpoint("anchored_inclusive_backfill_and_replay")

        check = "committed virtual clock"
        s.reject(_tick(38), check)
        s.reject(_register("other job", 38, 1, 1), check)
        for config in [(11, 8, True), (10, 9, True), (10, 8, False)]:
            interval, ttl, forbid = config
            s.reject(_register(main, 900, interval, ttl, forbid=forbid), "conflicting registration")
        s.expect(_tick(39), {"created": 0}, check)
        s.expect(_inspect(main), main_view(_pending(15, 25, 35)), check)
        ctx.checkpoint("successful_clock_and_rejected_write_isolation")

        s.reject(_lease("acquire", main, 25, worker, 39), "job overlap: older pending run")
        action = _lease("acquire", main, 15, worker, 39)
        first = _grant(s.call(action, "initial grant"), 15, worker, 47, "initial grant")
        s.reject(action, "active lease cannot be granted again")
        s.reject(_lease("acquire", main, 35, worker, 44), "job overlap: older live run")
        renewed = first | {"lease_until_ms": 52}
        s.expect(_report("heartbeat", main, first, 44), renewed, "heartbeat refreshes from current time")
        s.reject(_lease("acquire", main, 15, worker, 47), "heartbeat must protect past original lease expiry")
        s.reject(_lease("acquire", main, 25, worker, 52), "job overlap: older expired run")
        ctx.checkpoint("oldest_unfinished_blocks_overlap")
        # Each report is tried before a takeover, with the still-recorded owner
        # and token, at the exact inclusive expiry boundary.
        for command in ("heartbeat", "complete", "fail"):
            s.reject(_report(command, main, renewed, 52), f"lease expiry: {command} at deadline")
        s.expect(_inspect(main), main_view([renewed, *_pending(25, 35)]), "lease expiry leaves lease visible")
        ctx.checkpoint("heartbeat_and_inclusive_expiry")

        action = _lease("acquire", main, 15, worker, 52)
        current = _grant(s.call(action, "same-worker takeover"), 15, worker, 60, "same-worker takeover",
                         after=first["token"])
        for command in ("heartbeat", "complete", "fail"):
            s.reject(_report(command, main, renewed, 56), f"stale ownership: {command} with superseded token")
            s.reject(_report(command, main, current, 56, worker=worker + " "),
                     f"stale ownership: {command} with wrong worker and current token")
            s.reject(_report(command, main, current, 56, token=0), f"stale ownership: {command} with zero token")
        s.expect(_inspect(main), main_view([current, *_pending(25, 35)]), "stale ownership changed the new lease")
        completed = current | {"status": "completed"}
        s.expect(_report("complete", main, current, 53), completed, "fresh owner can complete after stale reports")
        ctx.checkpoint("same_worker_reclaim_fences_stale_reports")

        action = _lease("acquire", main, 25, "next", 53)
        second = _grant(s.call(action, "cross-slot grant"), 25, "next", 61, "cross-slot grant", after=current["token"])
        failed = second | {"status": "failed"}
        s.expect(_report("fail", main, second, 54), failed, "terminal failure retains the last grant")
        for terminal in (completed, failed):
            s.reject(_lease("acquire", main, terminal["run_id"], "no replay", 900), "terminal run must never reopen")
            s.reject(_report("heartbeat", main, terminal, 54), "terminal run cannot renew")
            s.reject(_report("complete", main, terminal, 54), "terminal run cannot be completed again")
            s.reject(_report("fail", main, terminal, 54), "terminal run cannot be failed again")
        action = _lease("acquire", main, 35, "after failure", 54)
        third = _grant(s.call(action, "failed head unblocks queue"), 35, "after failure", 62,
                       "failed head unblocks queue", after=second["token"])
        s.expect(_register(main, 54, 10, 8), _OK, "registration replay with nonempty run history")
        main_runs = [completed, failed, third]
        s.expect(_inspect(main), main_view(main_runs), "replay retained run history and fences")
        ctx.checkpoint("terminal_records_and_cross_slot_fencing")

        check = "overlap=false permits independent slots"
        s.expect(_tick(68), {"created": 5}, check)
        side_grants = {}
        last = 0
        for slot in (68, 28, 48):
            action = _lease("acquire", side, slot, worker, 68)
            lease = _grant(s.call(action, check), slot, worker, 82, check, after=last)
            last, side_grants[slot] = lease["token"], lease
        s.reject(_report("fail", side, side_grants[28], 69, token=side_grants[68]["token"]),
                 "stale ownership: token granted to another run of the same job")
        side_grants[68] |= {"status": "completed"}
        s.expect(_report("complete", side, side_grants[68], 69), side_grants[68], check)
        s.expect(_inspect(side), side_view([side_grants[slot] for slot in (28, 48, 68)]), check)
        s.expect(_inspect(main), main_view([*main_runs, *_pending(45, 55, 65)]), "unrelated job history was altered")
        s.expect(("verify",), _OK, "store consistency")
        ctx.checkpoint("positive_overlap_and_job_isolation")
        self._invalid_and_bounds(ctx)

    @staticmethod
    def _invalid_and_bounds(ctx):
        s = _Store(ctx, "bounds")
        job, worker, top = "limits", "worker", _MAX_INT64
        check = "numeric validation and int64 arithmetic"
        for action in [
            _tick(-1), _tick(top + 1), _tick("not-numeric"), (*_tick(0), "--job-id", job),
            _register("", 0, 1, 1), _register(job, 0, 0, 1), _register(job, 0, 1, -1),
        ]:
            s.reject(action, check)
        _rejected(ctx.run_raw([str(s.bin), "verify"], timeout=10), "mandatory --state")
        s.expect(_register(job, top - 15, 5, 7), _OK, check)
        s.expect(_tick(top - 10), {"created": 1}, check)
        slot = top - 10
        s.reject(_lease("acquire", job, slot, "", slot), "worker ID must not be empty")
        s.reject(_lease("acquire", job, slot + 5, worker, slot), "cannot claim an unmaterialized slot")
        s.reject(_lease("acquire", job, slot - 1, worker, slot), "cannot claim an off-schedule slot")
        s.reject(_lease("acquire", job, slot, worker, top - 6), "acquire lease expiry overflow")
        action = _lease("acquire", job, slot, worker, slot)
        lease = _grant(s.call(action, check), slot, worker, top - 3, check)
        s.reject(_report("heartbeat", job, lease, top - 6), "heartbeat lease expiry overflow")
        lease_top = lease | {"lease_until_ms": top}
        s.expect(_report("heartbeat", job, lease, top - 7), lease_top, check)
        s.expect(_tick(top), {"created": 2}, check)
        s.expect(_tick(top), {"created": 0}, check)
        s.reject(_report("complete", job, lease_top, top), "lease expiry at the maximum clock")
        s.expect(_inspect(job), _view(job, 5, 7, True, [lease_top, *_pending(top - 5, top)]), check)
        s.expect(("verify",), _OK, check)
        s.reject(_inspect("no such job"), "inspect cannot invent a registration")
        s.reject((*_inspect(job), "--now-ms", top), "inspect does not accept a clock argument")
        s.reject(("verify", "--job-id", job), "verify cannot narrow to one job")
        ctx.checkpoint("invalid_input_and_int64_boundary")

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        s = _Store(ctx, "concurrent")
        dispatch, side = "dispatch", "replenish independently"
        dispatch_view = lambda runs: _view(dispatch, 10, 15, True, runs)
        side_view = lambda runs: _view(side, 20, 40, False, runs)
        check = "contention setup"
        s.expect(_register(dispatch, 0, 10, 15), _OK, check)
        s.expect(_register(side, 0, 20, 40, forbid=False), _OK, check)
        s.expect(_tick(20), {"created": 3}, check)
        action = _lease("acquire", side, 20, "prior worker", 20)
        prior = _grant(s.call(action, check), 20, "prior worker", 60, check)
        old_ack = prior | {"status": "completed"}
        s.expect(_report("complete", side, prior, 20), old_ack, check)
        s.expect(_tick(40), {"created": 3}, check)

        check = "claim contention"
        secondary = "separate worker"
        claimant_names = ["paused contender", *(f"contender {n}" for n in range(7))]
        claims = [_lease("acquire", dispatch, 10, worker, 40) for worker in claimant_names]
        results = s.wave(claims[0], [*claims[1:],
            _lease("acquire", dispatch, 20, "cannot leapfrog the head", 40),
            _lease("acquire", side, 40, secondary, 40),
            _inspect(dispatch), _inspect(side),
        ], check)
        claim_results = results[:len(claims)]
        blocked, unrelated, dispatch_snapshot, side_snapshot = results[len(claims):]
        winners = [(worker, result) for worker, result in zip(claimant_names, claim_results, strict=True)
                   if result.returncode == 0]
        _require(len(winners) == 1, check, f"same-slot acquires must have exactly one winner, got {len(winners)}")
        worker, winner = winners[0]
        head = _grant(_json(winner, check), 10, worker, 55, check)
        for result in [*claim_results, blocked]:
            if result is not winner:
                _rejected(result, check)
        separate = _grant(_json(unrelated, f"{check}: independent job must still acquire"),
                          40, secondary, 80, check, after=old_ack["token"])
        old_main = _pending(10, 20, 30, 40)
        new_main = [head, *_pending(20, 30, 40)]
        _one_of(_json(dispatch_snapshot, check), [dispatch_view(old_main), dispatch_view(new_main)], check)
        _one_of(_json(side_snapshot, check), [side_view([old_ack, _run(40)]), side_view([old_ack, separate])], check)
        s.expect(_inspect(dispatch), dispatch_view(new_main), f"{check}: same-slot ACK not retained")
        s.expect(_inspect(side), side_view([old_ack, separate]), f"{check}: independent job lost an ACK")
        ctx.checkpoint("one_claim_winner_and_independent_job_progress")

        # At t=55 the previous claimant loses authority. Use that stale worker
        # alongside two authorized reporters and two tick processes at t=60.
        check = "tick and completion contention"
        fresh_worker = "replacement in mixed wave"
        action = _lease("acquire", dispatch, 10, fresh_worker, 55)
        fresh = _grant(s.call(action, check), 10, fresh_worker, 70, check, after=head["token"])
        completion = _report("complete", dispatch, fresh, 60)
        tick_a, tick_b, done_a, done_b, stale_hb, stale_fail, renew, m0, m1, s0, s1, verify = s.wave(
            _tick(60), [
                _tick(60), completion, completion,
                _report("heartbeat", dispatch, head, 60), _report("fail", dispatch, head, 60),
                _report("heartbeat", side, separate, 60),
                _inspect(dispatch), _inspect(dispatch), _inspect(side), _inspect(side), ("verify",),
            ], check,
        )
        counts = [_json(tick_a, check), _json(tick_b, check)]
        _one_of(counts, [[{"created": 3}, {"created": 0}], [{"created": 0}, {"created": 3}]], check)
        new_head = fresh | {"status": "completed"}
        successes = [r for r in (done_a, done_b) if r.returncode == 0]
        _require(len(successes) == 1, check, "duplicate completion must acknowledge exactly one terminal transition")
        _same(_json(successes[0], check), new_head, check)
        for result in (done_a, done_b):
            if result is not successes[0]:
                _rejected(result, check)
        for result in (stale_hb, stale_fail):
            _rejected(result, "stale ownership in mixed contention wave")
        extended = separate | {"lease_until_ms": 100}
        _same(_json(renew, check), extended, check)
        _same(_json(verify, check), _OK, check)
        for result in (m0, m1):
            _one_of(_json(result, check), [dispatch_view([run, *_pending(20, 30, 40), *extra])
                                         for run, extra in product((fresh, new_head), ([], _pending(50, 60)))], check)
        for result in (s0, s1):
            _one_of(_json(result, check), [side_view([old_ack, run, *extra])
                                         for run, extra in product((separate, extended), ([], _pending(60)))], check)
        s.expect(_inspect(dispatch), dispatch_view([new_head, *_pending(20, 30, 40, 50, 60)]),
                 f"{check}: completion or scheduled slots lost")
        s.expect(_inspect(side), side_view([old_ack, extended, _run(60)]), f"{check}: independent job lost ACKs")
        s.expect(_tick(60), {"created": 0}, f"{check}: tick replay duplicated slots")
        s.expect(("verify",), _OK, check)
        ctx.checkpoint("ticks_reports_and_serial_inspect_snapshots")

        check = "progress after contending mutations"
        action = _lease("acquire", dispatch, 20, "next after racing completion", 60)
        following = _grant(s.call(action, check), 20, "next after racing completion", 75, check,
                           after=fresh["token"])
        s.expect(_report("fail", dispatch, following, 61), following | {"status": "failed"}, check)
        s.expect(_inspect(side), side_view([old_ack, extended, _run(60)]), check)
        s.expect(("verify",), _OK, check)
        ctx.checkpoint("fresh_fence_after_racing_terminal_ack")

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        ctx.details.update(interruptions={}, real_sigkill_count=0, settled_sigkill_count=0, settled_scenarios=[])
        for scenario in self.crash_scenarios:
            self._crash_case(ctx, scenario)

    @staticmethod
    def _crash_case(ctx, scenario):
        s = _Store(ctx, scenario)
        main, side = "primary queue", "untouched audit"
        main_view = lambda runs: _view(main, 10, 9, True, runs)
        side_view = lambda runs: _view(side, 30, 40, False, runs)
        check = f"{scenario} crash setup"
        s.expect(_register(main, 0, 10, 9), _OK, check)
        s.expect(_register(side, 0, 30, 40, forbid=False), _OK, check)
        s.expect(_tick(30), {"created": 4}, check)
        action = _lease("acquire", main, 10, "settled dispatcher", 30)
        anchor = _grant(s.call(action, check), 10, "settled dispatcher", 39, check)
        prior_main = anchor | {"status": "completed"}
        s.expect(_report("complete", main, anchor, 30), prior_main, check)
        action = _lease("acquire", side, 30, "audit dispatcher", 30)
        audit = _grant(s.call(action, check), 30, "audit dispatcher", 70, check)
        prior_side = audit | {"status": "failed"}
        s.expect(_report("fail", side, audit, 30), prior_side, check)
        worker, slot = "original holder", 20
        head = _run(slot)
        if scenario != "tick_publication":
            action = _lease("acquire", main, slot, worker, 30)
            head = _grant(s.call(action, check), slot, worker, 39, check, after=anchor["token"])
        before_main = main_view([prior_main, head, _run(30)])
        before_side = side_view([prior_side])
        s.expect(_inspect(main), before_main, check)
        s.expect(_inspect(side), before_side, check)
        s.expect(("verify",), _OK, check)

        replacement = "new holder after loss"
        paused, retry_at = {
            "tick_publication": (_tick(60), 31),
            "acquire_takeover": (_lease("acquire", main, slot, replacement, 39), 38),
            "complete_publication": (_report("complete", main, head, 36), 35),
            "heartbeat_publication": (_report("heartbeat", main, head, 35), 34),
        }[scenario]
        s.interrupt(scenario, paused)
        # No edits, cleanup commands, or filesystem-layout knowledge: a new
        # process must recover by itself. The hook is before publication, so
        # both run data *and* the committed virtual clock must still be old.
        check = f"crash corruption: {scenario} must preserve the pre-publication store"
        s.expect(("verify",), _OK, check)
        s.expect(_inspect(main), before_main, check)
        s.expect(_inspect(side), before_side, check)
        s.expect(_tick(retry_at), {"created": 0}, check)

        check = f"{scenario}: post-crash retry and fencing"
        following_slots = _pending(30)
        side_runs = [prior_side]
        if scenario == "tick_publication":
            s.expect(paused, {"created": 4}, check)
            s.expect(paused, {"created": 0}, check)
            action = _lease("acquire", main, slot, replacement, 60)
            head = _grant(s.call(action, check), slot, replacement, 69, check, after=anchor["token"])
            completed = head | {"status": "completed"}
            s.expect(_report("complete", main, head, 60), completed, check)
            following_slots = _pending(30, 40, 50, 60)
            side_runs.append(_run(60))
        elif scenario == "acquire_takeover":
            s.reject(_report("complete", main, head, 39), f"{check}: lease expiry")
            takeover = _grant(s.call(paused, check), slot, replacement, 48, check, after=head["token"])
            s.reject(_report("fail", main, takeover, 39, token=head["token"]), f"{check}: stale ownership")
            s.reject(_report("heartbeat", main, head, 39), f"{check}: stale ownership")
            completed = takeover | {"status": "completed"}
            s.expect(_report("complete", main, takeover, 39), completed, check)
        elif scenario == "complete_publication":
            completed = head | {"status": "completed"}
            s.expect(paused, completed, check)
            s.reject(paused, f"{check}: terminal completion is not repeatable")
            s.reject(_lease("acquire", main, slot, replacement, 36), f"{check}: terminal run cannot reopen")
            action = _lease("acquire", main, 30, replacement, 36)
            following_slots = [_grant(s.call(action, check), 30, replacement, 45, check, after=head["token"])]
        else:  # heartbeat_publication
            extended = head | {"lease_until_ms": 44}
            s.expect(paused, extended, check)
            s.reject(_lease("acquire", main, slot, replacement, 39), f"{check}: retry must extend the live lease")
            s.reject(_report("fail", main, extended, 44), f"{check}: lease expiry")
            action = _lease("acquire", main, slot, replacement, 44)
            takeover = _grant(s.call(action, check), slot, replacement, 53, check, after=head["token"])
            s.reject(_report("complete", main, extended, 44), f"{check}: stale ownership")
            completed = takeover | {"status": "completed"}
            s.expect(_report("complete", main, takeover, 44), completed, check)
        s.expect(_inspect(main), main_view([prior_main, completed, *following_slots]), check)
        s.expect(_inspect(side), side_view(side_runs), check)
        s.expect(("verify",), _OK, check)
        ctx.details["settled_sigkill_count"] += 1
        ctx.details["settled_scenarios"].append(scenario)
        ctx.checkpoint(scenario)


register_program_service(_FencedCronSupervisor())
