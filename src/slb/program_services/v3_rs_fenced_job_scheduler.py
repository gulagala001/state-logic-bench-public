"""Certify the scheduler through HTTP, the sink ledger, and a crashable volume."""

from __future__ import annotations

import http.client
import json
import os
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from slb.program_services import register_program_service
from slb.program_services._v3_helpers import (
    ClockSample,
    ExternalLedgerStub,
    barrier_wave,
    http_json,
    pick_free_port,
    poll_until,
    wait_http_ready,
    with_sigstop_pause,
)
from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext


def _check(condition: Any, message: str) -> None:
    if not condition:
        raise CandidateProgramError(message)


def _ok(status: int) -> bool:
    return 200 <= status < 300


@dataclass
class _Gate:
    arrived: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)


def _artifact(label: str) -> dict:
    return {"name": f"{label}.tar", "digest": secrets.token_hex(16), "paths": ["bin/tool", "share/说明"]}


def _sink(method: str, path: str, body: dict | None, stub: ExternalLedgerStub) -> tuple[int, Any]:
    """A publish is irreversible, not an idempotent PUT masquerading as one."""
    with stub.condition:
        receipts = stub.state.setdefault("receipts", {})
        high = stub.state.setdefault("high_fences", {})
        if method == "GET" and path.startswith("/commits/"):
            receipt = receipts.get(path.removeprefix("/commits/"))
            return (200, receipt) if receipt is not None else (404, None)
        if method != "POST" or path != "/commits" or body is None:
            return 404, None
        job, token = body.get("job_id"), body.get("fencing_token")
        if not isinstance(job, str) or type(token) is not int or token <= 0 or "output" not in body:
            return 400, None
        receipt = {"job_id": job, "fencing_token": token, "output": body["output"]}
        fault = stub.fault if stub.fault.get("job", job) == job else {"mode": "ok"}
        mode = fault["mode"]
        gate = fault.get("gate")
        if token < high.get(job, 0):
            result, reply = "fenced", (409, None)
        elif job in receipts:
            result, reply = "duplicate", (409, None)
        elif mode == "sticky_503":
            result, reply = "unavailable", (503, None)
        elif mode == "hold_before_commit":
            result, reply = "interrupted", None
        else:
            receipts[job] = receipt
            result, reply = "published", None if mode == "drop_after_commit" else (201, receipt)
        high[job] = max(token, high.get(job, 0))
        stub.records.append({**receipt, "result": result})
        stub.condition.notify_all()
    if reply is not None:
        return reply
    if gate is not None:
        gate.arrived.set()
        gate.release.wait(timeout=12)
    raise ConnectionAbortedError("fault cut the publish exchange")


class _Scheduler:
    def __init__(self, ctx: ProgramServiceContext, sink: ExternalLedgerStub, label: str):
        self.ctx = ctx
        self.sink = sink
        self.label = label
        self.data = ctx.workdir / secrets.token_hex(16)
        self.data.mkdir()
        self.proc = None
        self.url = ""
        self.start()

    def start(self) -> None:
        binary = self.ctx.build_rust_binary("job-scheduler")
        self.port = pick_free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.proc = self.ctx.spawn([
            str(binary), "--port", str(self.port), "--data-dir", str(self.data), "--sink-url", self.sink.url,
        ])
        try:
            wait_http_ready(self.ctx, self.url, self.proc)
        except http.client.HTTPException as exc:
            raise CandidateProgramError(f"{self.label}: malformed readiness exchange: {exc}") from exc

    def kill(self) -> None:
        _check(self.proc is not None and self.ctx.sigkill(self.proc), f"{self.label}: no live daemon to SIGKILL")
        self.ctx.details.setdefault("sigkill_scenarios", []).append(self.label)
        self.proc = None

    def kill_during_submit(self, body: dict) -> None:
        # No reply is observed: the submission may or may not survive. There
        # is no portable way to know if a snapshot rename was reached.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=min(6, self.ctx.remaining()))
        try:
            conn.request("POST", "/jobs", json.dumps(body), {"Content-Type": "application/json"})
            self.kill()
        except OSError as exc:
            raise CandidateProgramError(f"{self.label}: could not send the crash-time submission: {exc}") from exc
        finally:
            conn.close()

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
        try:
            return http_json(self.url, method, path, body=body, timeout=min(6, self.ctx.remaining()))
        except (OSError, http.client.HTTPException) as exc:
            raise CandidateProgramError(f"{self.label}: {method} {path}: {exc}") from exc

    @staticmethod
    def submission(parents=(), group=None, limit=None) -> dict:
        body = {"idempotency_key": secrets.token_hex(12), "parents": list(parents), "payload": _artifact("build")}
        if group is not None:
            body.update(group=group, group_limit=limit)
        return body

    def submit(self, body: dict) -> str:
        code, result = self.request("POST", "/jobs", body)
        job_id = result.get("job_id") if isinstance(result, dict) else None
        _check(_ok(code) and isinstance(job_id, str) and job_id, f"submit did not return a job ID: {code}, {result!r}")
        return job_id

    def claim(self, worker: str, lease_ms: int = 30_000) -> dict | None:
        code, lease = self.request("POST", "/claim", {"worker_id": worker, "lease_ms": lease_ms})
        _check(_ok(code), f"claim rejected: {code}, {lease!r}")
        if lease is None:
            return None
        _check(isinstance(lease, dict) and isinstance(lease.get("job_id"), str)
               and type(lease.get("fencing_token")) is int and lease["fencing_token"] > 0
               and type(lease.get("lease_ms")) is int and lease["lease_ms"] > 0
               and "payload" in lease, f"claim returned an invalid lease: {lease!r}")
        return {**lease, "worker_id": worker}

    def wait_lease_window(self, lease: dict, *, margin: float = 0.08) -> None:
        _check(lease["lease_ms"] < (self.ctx.remaining() - margin) * 1000,
               "granted lease would outlast the scenario's wall budget")
        ClockSample.now().wait_elapsed(lease["lease_ms"] / 1000 + margin)

    def heartbeat(self, lease: dict, duration: int) -> int:
        code, _ = self.request("POST", f"/jobs/{lease['job_id']}/heartbeat", {
            "worker_id": lease["worker_id"], "fencing_token": lease["fencing_token"], "lease_ms": duration,
        })
        return code

    def complete(self, lease: dict, output: Any) -> int:
        code, _ = self.request("POST", f"/jobs/{lease['job_id']}/complete", {
            "worker_id": lease["worker_id"], "fencing_token": lease["fencing_token"], "output": output,
        })
        return code

    def state(self, job: str) -> str:
        code, body = self.request("GET", f"/jobs/{job}")
        _check(_ok(code) and isinstance(body, dict) and isinstance(body.get("state"), str),
               f"could not inspect job {job}: {code}, {body!r}")
        return body["state"]

    def published(self, lease: dict, output: Any) -> None:
        job = lease["job_id"]
        poll_until(self.ctx, lambda: self.state(job) == "succeeded", timeout=8,
                   description=f"job {job} to succeed")
        with self.sink.lock:
            receipt = self.sink.state.get("receipts", {}).get(job)
            attempts = [r["result"] for r in self.sink.records if r["job_id"] == job]
        _check(receipt == {"job_id": job, "fencing_token": lease["fencing_token"], "output": output},
               f"job {job} succeeded without the authoritative sink receipt: {receipt!r}")
        _check(attempts.count("published") == 1 and not {"duplicate", "fenced"}.intersection(attempts),
               f"job {job} retried an irreversible publish: {attempts!r}")

    def finish(self, lease: dict, label: str) -> Any:
        output = _artifact(label)
        _check(_ok(self.complete(lease, output)), f"completion was rejected for {lease['job_id']}")
        self.published(lease, output)
        return output

    def expect_attempt(self, job: str, result: str) -> None:
        self.sink.wait_records(lambda records: any(r["job_id"] == job and r["result"] == result for r in records),
                               timeout=min(8, self.ctx.remaining()))


def _claimed(lease: dict | None, job: str) -> dict:
    _check(lease is not None and lease["job_id"] == job, f"expected runnable job {job}, got {lease!r}")
    return lease


def _log_prefixes(data: Path) -> dict[Path, tuple[tuple[int, int], bytes]]:
    """Sample plausible log files, not arbitrary scheduler state files."""
    prefixes = {}
    for path in data.rglob("*"):
        if (path.suffix.lower() not in {".wal", ".log", ".journal", ".jsonl", ".ndjson"}
                or path.is_symlink() or not path.is_file()):
            continue
        stat = path.stat()
        if 0 < stat.st_size <= 1024 * 1024:
            prefixes[path] = ((stat.st_dev, stat.st_ino), path.read_bytes())
    return prefixes


def _tear_log_tail(prefixes: dict[Path, tuple[tuple[int, int], bytes]]) -> bool:
    # A name alone isn't evidence of a WAL. Require growth on the same inode
    # with the old bytes intact, so atomic snapshot replacement never qualifies.
    for path, (identity, prefix) in prefixes.items():
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("r+b") as stream:
            stat = os.fstat(stream.fileno())
            growth = stat.st_size - len(prefix)
            if (stat.st_dev, stat.st_ino) != identity or growth < 2 or stream.read(len(prefix)) != prefix:
                continue
            fragment = stream.read(min(5, growth - 1))
            stream.seek(0, os.SEEK_END)
            stream.write(fragment)
            stream.flush()
            os.fsync(stream.fileno())
            return True
    return False


class FencedJobScheduler:
    name = "rs_fenced_job_scheduler"
    profile_revisions = {"concurrent": 2}
    max_in_flight = 8
    crash_scenarios = ("A_interrupted_publish", "B_lost_publish_reply", "C_torn_durable_tail")

    def functional(self, ctx: ProgramServiceContext) -> None:
        with ExternalLedgerStub(_sink) as sink:
            d = _Scheduler(ctx, sink, "functional")
            upstream = d.submission()
            root = d.submit(upstream)
            _check(d.submit(upstream) == root, "submission retry created a second job")
            child_body = d.submission(parents=(root,))
            child = d.submit(child_body)
            ctx.checkpoint("idempotent_dag_submission")

            lease = _claimed(d.claim("compiler", 900), root)
            _check(lease["payload"] == upstream["payload"], "claim lost the build payload")
            _check(d.claim("eager-worker") is None, "dependent job escaped before its parent succeeded")
            _check(_ok(d.heartbeat(lease, 7_000)), "live worker could not renew its lease")
            d.wait_lease_window(lease)
            _check(d.claim("eager-worker") is None, "renewed lease was given away")
            output = d.finish(lease, "object-code")
            ctx.checkpoint("heartbeat_preserves_ownership")

            dependent = _claimed(d.claim("linker"), child)
            _check(dependent["payload"] == child_body["payload"], "dependency claim lost its build payload")
            d.finish(dependent, "linked")
            d.complete(lease, output)  # A backward retry may be rejected, but never sent upstream again.
            d.published(lease, output)
            _check(d.claim("idle") is None, "succeeded work could be claimed again")
            ctx.checkpoint("dependency_and_irreversible_publish")

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        with ExternalLedgerStub(_sink) as sink:
            d = _Scheduler(ctx, sink, "concurrent")
            body = d.submission()
            ids = barrier_wave(ctx, [lambda: d.submit(body)] * self.max_in_flight)
            _check(len(set(ids)) == 1, "concurrent idempotency retries forked one submission")
            leases = self._wave(ctx, d, "same-job")
            _check(len(leases) == 1, "one job was claimed more than once in the same wave")
            lease = _claimed(leases[0], ids[0])
            output = _artifact("coalesced")
            retries = barrier_wave(ctx, [lambda: d.complete(lease, output)] * self.max_in_flight)
            _check(any(map(_ok, retries)), "all concurrent completion retries failed")
            d.published(lease, output)
            ctx.checkpoint("single_claim_under_contention")

            group = secrets.token_hex(8)
            roots = {d.submit(d.submission(group=group, limit=2)) for _ in range(5)}
            other = d.submit(d.submission(group=secrets.token_hex(8), limit=1))
            wave = self._wave(ctx, d, "quota")
            _check(all(l["job_id"] in roots | {other} for l in wave), "claim wave returned an unknown job")
            _check(sum(l["job_id"] in roots for l in wave) <= 2, "concurrent claims exceeded group quota")
            _check(len(wave) == 3, "quota prevented runnable work in this or an independent group")
            group_leases = [l for l in wave if l["job_id"] in roots]
            done, held = group_leases
            d.finish(done, "first-slot")
            wave2 = self._wave(ctx, d, "refill")
            todo = roots - {done["job_id"], held["job_id"]}
            _check(len(wave2) == 1 and wave2[0]["job_id"] in todo,
                   "one released slot did not admit exactly one eligible group member")
            d.finish(held, "second-slot")
            d.finish(wave2[0], "refill")
            todo.remove(wave2[0]["job_id"])
            wave3 = self._wave(ctx, d, "last-roots")
            _check({l["job_id"] for l in wave3} == todo, "runnable roots were starved")

            # The child has no quota to hide a bad dependency check. Make only
            # a non-first parent unfinished when workers race to claim it.
            parents = sorted(roots)
            last_parent = next(l for l in wave3 if l["job_id"] != parents[0])
            child = d.submit(d.submission(parents=parents))
            for lease in wave3:
                if lease != last_parent:
                    d.finish(lease, "root")
            _check(not self._wave(ctx, d, "premature-fan-in"), "fan-in job escaped with a non-first parent unfinished")
            d.finish(last_parent, "last-parent")
            d.finish(_claimed(d.claim("fan-in"), child), "fan-in")
            d.finish(next(l for l in wave if l["job_id"] == other), "independent")
            ctx.checkpoint("quota_and_dependency_races")

            self._fencing(ctx, d)
            ctx.checkpoint("revoked_worker_fenced")

    def _wave(self, ctx: ProgramServiceContext, d: _Scheduler, label: str) -> list[dict]:
        wave = [l for l in barrier_wave(ctx, [lambda n=n: d.claim(f"{label}-{n}")
                                             for n in range(self.max_in_flight)]) if l is not None]
        _check(len({l["job_id"] for l in wave}) == len(wave), "duplicate job lease in a claim wave")
        return wave

    def _fencing(self, ctx: ProgramServiceContext, d: _Scheduler) -> None:
        # Losing a lease must also free its live-work slot. An ungrouped
        # re-claim would miss schedulers that charge dead leases forever.
        group = secrets.token_hex(8)
        job = d.submit(d.submission(group=group, limit=1))
        worker = "reconnected-compiler"
        old = _claimed(d.claim(worker, 450), job)
        # A stop-the-world pause counts against the worker's lease. The worker
        # comes back with a new session under the SAME logical worker identity.
        with_sigstop_pause(d.proc, lambda: d.wait_lease_window(old))
        stale_output = _artifact("abandoned-attempt")
        _check(not _ok(d.complete(old, stale_output)), "expired lease could publish before re-claim")
        live = _claimed(poll_until(ctx, lambda: d.claim(worker, 1_200),
                                   description="new lease in a single-slot group after expiry"), job)
        _check(live["fencing_token"] > old["fencing_token"], "re-claim did not advance its fencing token")
        wrong_worker = {**live, "worker_id": "unrelated-worker"}
        _check(not _ok(d.heartbeat(old, 7_000)), "stale fencing token could heartbeat")
        _check(not _ok(d.heartbeat(wrong_worker, 7_000)), "unrelated worker could heartbeat with the current token")
        stale, wrong = barrier_wave(ctx, [lambda: d.complete(old, stale_output),
                                          lambda: d.complete(wrong_worker, stale_output)])
        _check(not _ok(stale), "stale fencing token was allowed to complete")
        _check(not _ok(wrong), "unrelated worker was allowed to complete")
        _check(d.claim(wrong_worker["worker_id"]) is None, "rejected heartbeat released the active lease")
        with d.sink.lock:
            _check(not any(r["job_id"] == job for r in d.sink.records), "invalid lease touched the artifact sink")
        # A rejection response must not have quietly renewed the lease.
        d.wait_lease_window(live)
        successor = d.claim("replacement-compiler")
        _check(successor is not None, "rejected heartbeat extended the current lease")
        successor = _claimed(successor, job)
        _check(successor["fencing_token"] > live["fencing_token"], "expired lease was not fenced on replacement")
        # Submit the rival only after replacement, so scheduling order is unconstrained.
        rival = d.submit(d.submission(group=group, limit=1))
        _check(d.claim("rival") is None, "reclaimed lease did not occupy its group")
        authoritative = d.finish(successor, "authoritative-attempt")
        _check(not _ok(d.complete(old, stale_output)), "old completion could overwrite a published artifact")
        d.published(successor, authoritative)
        d.finish(_claimed(d.claim("rival"), rival), "rival")

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        for scenario, run in zip(self.crash_scenarios, (self._interrupted, self._reply_lost, self._torn), strict=True):
            with ExternalLedgerStub(_sink) as sink:
                run(ctx, _Scheduler(ctx, sink, scenario), sink)
                ctx.checkpoint(scenario)

    def _interrupted(self, ctx: ProgramServiceContext, d: _Scheduler, sink: ExternalLedgerStub) -> None:
        group = secrets.token_hex(8)
        job = d.submit(d.submission(group=group, limit=1))
        lease = _claimed(d.claim("uploader", 1_000), job)
        output = _artifact("sink-outage")
        rival = d.submit(d.submission(group=group, limit=1))
        child = d.submit(d.submission(parents=(job,)))
        sink.set_fault("sticky_503", job=job)
        _check(_ok(d.complete(lease, output)), "completion was not accepted during a temporary sink outage")
        d.expect_attempt(job, "unavailable")
        d.wait_lease_window(lease)
        _check(d.state(job) != "succeeded", "unpublished output was shown as succeeded")
        _check(d.claim("racing-worker") is None, "pending publish released its job, quota slot, or dependent too early")
        healthy = d.submit(d.submission())
        d.finish(_claimed(d.claim("unrelated-compiler"), healthy), "independent-during-outage")

        gate = _Gate()
        sink.set_fault("hold_before_commit", gate=gate, job=job)

        def claim_unrelated() -> dict:
            unrelated = d.submit(d.submission())
            return _claimed(d.claim("compiler-during-held-publish"), unrelated)

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                _check(gate.arrived.wait(min(8, ctx.remaining())), "pending job did not resume dispatch after a 503")
                # Don't give a blocked scheduler time to win by timing out its
                # sink exchange. Neither of these operations calls the sink.
                try:
                    independent = pool.submit(claim_unrelated).result(timeout=min(0.5, ctx.remaining()))
                except TimeoutError as exc:
                    raise CandidateProgramError("unrelated submit and claim stalled behind a held sink commit") from exc
                d.kill()
            finally:
                gate.release.set()
        with sink.lock:
            _check(job not in sink.state.get("receipts", {}), "pre-commit crash crossed the sink boundary")
        sink.clear_fault()
        d.start()
        d.expect_attempt(job, "published")  # Must recover without a client completion retry.
        d.published(lease, output)
        leaves = [d.claim("restart-worker-1"), d.claim("restart-worker-2")]
        _check(all(leaves) and {l["job_id"] for l in leaves} == {rival, child},
               "recovered publish did not release the group and unlock its descendant")
        for leaf in leaves:
            d.finish(leaf, "after-recovery")
        d.finish(independent, "claimed-during-held-publish")

    def _reply_lost(self, ctx: ProgramServiceContext, d: _Scheduler, sink: ExternalLedgerStub) -> None:
        submission = d.submission()
        job = d.submit(submission)
        lease = _claimed(d.claim("publisher"), job)
        output = _artifact("committed-no-reply")
        child = d.submit(d.submission(parents=(job,)))
        gate = _Gate()
        sink.set_fault("drop_after_commit", gate=gate, job=job)
        with ThreadPoolExecutor(max_workers=1) as pool:
            completing = pool.submit(d.complete, lease, output)
            try:
                _check(gate.arrived.wait(min(8, ctx.remaining())), "publish never reached the lost-reply boundary")
                d.kill()
            finally:
                gate.release.set()
            try:
                completing.result(timeout=min(8, ctx.remaining()))
            except CandidateProgramError:
                pass  # The client cannot know whether the killed request was accepted.
        sink.clear_fault()
        d.start()
        d.published(lease, output)
        _check(d.submit(submission) == job, "idempotency mapping was lost in the publish crash")
        dependent = _claimed(d.claim("recovered-linker"), child)
        second = _artifact("lost-reply-without-restart")
        sink.set_fault("drop_after_commit", job=child)
        _check(_ok(d.complete(dependent, second)), "completion with lost sink reply was not accepted")
        d.published(dependent, second)
        d.complete(lease, output)
        d.published(lease, output)
        _check(d.claim("idle") is None, "published work was reissued after lost replies")

    def _torn(self, ctx: ProgramServiceContext, d: _Scheduler, _sink: ExternalLedgerStub) -> None:
        parent_body = d.submission()
        parent = d.submit(parent_body)
        root_lease = _claimed(d.claim("root"), parent)
        root_output = d.finish(root_lease, "already-published")
        survivor_body = d.submission()
        survivor = d.submit(survivor_body)
        survivor_lease = _claimed(d.claim("still-live"), survivor)
        _check(survivor_lease["payload"] == survivor_body["payload"], "claim lost the survivor's payload")
        child_body = d.submission(parents=(parent,))
        child = d.submit(child_body)
        before = _log_prefixes(d.data)
        old = _claimed(d.claim("crashed-compiler", 950), child)
        # Identify a growing log before killing, but only append to it once the
        # daemon is dead. Otherwise crash an unacknowledged submission without
        # modifying any files; its dependency keeps it out of recovery claims.
        after = _log_prefixes(d.data)
        logs = {path: (identity, prefix) for path, (identity, prefix) in before.items()
                if path in after and after[path][0] == identity
                and len(after[path][1]) > len(prefix) + 1 and after[path][1].startswith(prefix)}
        if logs:
            d.kill()
            _check(_tear_log_tail(logs), "identified append-only log was not available for tail injection")
            ctx.details["durability_fault"] = "torn_log_tail"
        else:
            interrupted = d.submission(parents=(survivor,))
            interrupted["payload"]["padding"] = secrets.token_hex(16 * 1024)
            d.kill_during_submit(interrupted)
            ctx.details["durability_fault"] = "killed_unacknowledged_submission"
        d.start()
        d.published(root_lease, root_output)
        new = _claimed(poll_until(ctx, lambda: d.claim("replacement"), description="crashed worker's job to re-lease"), child)
        _check(new["fencing_token"] > old["fencing_token"], "torn tail rolled back an issued fencing token")
        _check(new["payload"] == child_body["payload"], "torn-tail recovery lost the job payload")
        _check(d.submit(parent_body) == parent and d.submit(child_body) == child,
               "torn tail lost an acknowledged job's idempotency identity")
        _check(not _ok(d.complete(old, _artifact("obsolete"))), "pre-crash lease could complete after replacement")
        d.finish(new, "torn-tail-recovered")

        # A WAL reader might skip the torn tail but leave it in place, hiding
        # subsequent writes on the next restart. Claim before any submit retry
        # can recreate the fresh job and mask a durability loss.
        fresh_body = d.submission()
        fresh = d.submit(fresh_body)
        d.kill()
        d.start()
        fresh_lease = d.claim("second-restart")
        _check(fresh_lease is not None and fresh_lease["job_id"] == fresh,
               f"second restart lost the fresh job {fresh}: {fresh_lease!r}")
        _check(fresh_lease["payload"] == fresh_body["payload"], "second restart lost the fresh job's payload")
        _check(d.submit(fresh_body) == fresh, "second restart lost the fresh job's idempotency identity")
        d.finish(fresh_lease, "after-second-restart")
        d.finish(survivor_lease, "live-lease-survived-crashes")


register_program_service(FencedJobScheduler())
