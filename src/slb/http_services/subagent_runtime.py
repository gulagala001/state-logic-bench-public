"""Black-box profiles for the v2.1 subagent runtime.

An incident behind these checks: LangGraph #9106 reported a completed sibling
being rerun when resuming one of two parallel interrupts in a subgraph
(https://github.com/langchain-ai/langgraph/issues/9106). Here
that failure class is tested at a service boundary, along with worker loss and
report delivery. This is not a LangGraph compatibility test.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from uuid import uuid4

from slb.http_services import register_http_service
from slb.http_services._common import _JsonReplyHandler, _Listener, _require, _restart_with_listener
from slb.v2.http_downstream_proxy import HttpDownstreamProxy
from slb.v2.track_c_http import CandidateHTTPError, HttpServiceContext


class SubagentDownstream(_Listener):
    """Expose worker-shaped HTTP routes over the stock proxy's effect ledger.

    The shared grader creates a proxy with default effects and opaque receipts.
    The adapter translates only the wire protocol. Fault timing, SIGKILL, and
    effect accounting still come from real requests to that proxy; the adapter
    never answers a worker request without first consulting it.
    """

    def __init__(self, proxy: HttpDownstreamProxy) -> None:
        self.proxy = proxy

    @staticmethod
    def _slot(operation: str, task_id: str) -> tuple[str, str]:
        # Separate namespaces even if a caller's task ID includes a prefix.
        return {
            "execute": ("charge", task_id),
            "cancel": ("refund", f"cancel:{task_id}"),
            "clarify": ("refund", f"clarify:{task_id}"),
        }[operation]

    def output(self, operation, task_id, receipt):
        effect, _ = self._slot(operation, task_id)
        return f"Worker result {receipt[f'{effect}_id']}"

    def stats(self, operation, task_id):
        return self.proxy.stats(*self._slot(operation, task_id))

    def delay(self, operation, task_id, seconds):
        return self.proxy.delay(*self._slot(operation, task_id), seconds=seconds)

    def fail(self, operation, task_id, **kwargs):
        self.proxy.fail(*self._slot(operation, task_id), **kwargs)

    def kill_at(self, operation, task_id, phase, pid):
        self.proxy.kill_at(*self._slot(operation, task_id), phase, pid)

    def __enter__(self):
        proxy_port = int(self.proxy.url.rsplit(":", 1)[1])
        fixture = self

        class Handler(_JsonReplyHandler):
            def do_POST(self):
                fields = {
                    "/subagent/execute": ("topic", "instruction"),
                    "/subagent/cancel": (),
                    "/subagent/clarify": ("answer",),
                }.get(self.path)
                try:
                    if fields is None:
                        self.reply(404, {"error": "unknown worker route"})
                        return
                    try:
                        size = int(self.headers.get("Content-Length", "0"))
                        if not 0 < size <= 65_536:
                            raise ValueError("invalid body length")
                        body = json.loads(self.rfile.read(size))
                        required = ("task_id", "session_id", *fields)
                        if not isinstance(body, dict) or not all(
                            isinstance(body.get(key), str) and body[key] for key in required
                        ):
                            raise ValueError("invalid worker payload")
                    except (ValueError, RecursionError):
                        self.reply(400, {"error": "invalid worker payload"})
                        return
                    operation = self.path.rsplit("/", 1)[1]
                    effect, key = fixture._slot(operation, body["task_id"])
                    payload = {field: body[field] for field in required}
                    payload["idempotency_key"] = key
                    conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=5)
                    try:
                        conn.request("POST", f"/{effect}", json.dumps(payload),
                                     {"Content-Type": "application/json"})
                        response = conn.getresponse()
                        receipt = json.loads(response.read())
                        status = response.status
                    finally:
                        conn.close()
                    if not 200 <= status < 300:
                        self.reply(status, receipt)
                    elif operation == "cancel":
                        self.reply(200, {"status": "cancelled"})
                    elif operation == "execute" and "ask me to clarify" in body["instruction"].lower():
                        self.reply(200, {"status": "need_input", "question": "Which environment should I use?"})
                    else:
                        output = fixture.output(operation, body["task_id"], receipt)
                        self.reply(200, {"status": "completed", "output": output})
                except (OSError, http.client.HTTPException):
                    # Preserve a dropped connection (including a crash hook) as
                    # a missing reply, not as a fabricated worker outcome.
                    self.close_connection = True

        return self._start_listener(Handler, daemon=True)


def _runtime(ctx: HttpServiceContext):
    return _restart_with_listener(ctx, SubagentDownstream)


def _success(response, why):
    status, body = response
    _require(200 <= status < 300, f"{why}: expected success, got {response!r}")
    return body


def _invalid(response, why):
    _require(400 <= response[0] < 500, f"{why}: expected a client rejection, got {response!r}")


def _no_server_error(response, why):
    _require(200 <= response[0] < 300 or 400 <= response[0] < 500,
             f"{why}: expected success or a client rejection, got {response!r}")


def _label(value):
    # Accept equivalent vocabulary rather than insisting on one enum spelling.
    name = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    for canonical, aliases in {
        "completed": ("complete", "done", "success", "succeeded", "task_completed", "completion"),
        "cancelled": ("canceled", "task_cancelled", "task_canceled", "cancellation"),
        "need_input": ("needs_input", "waiting_for_input", "awaiting_input", "waiting", "clarification"),
        "failed": ("error", "failure", "task_failed"),
    }.items():
        if name == canonical or name in aliases:
            return canonical
    return name


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _post(ctx, path, payload):
    # Mutations are graded via status and later observation, not exact response
    # bodies. In particular a 204 acknowledgement has no JSON for ctx.request
    # to parse. Use the same context port, socket timeout and wall deadline.
    conn = ctx.http_connection()
    try:
        conn.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
        reply = conn.getresponse()
        return reply.status, reply.reason
    except (OSError, http.client.HTTPException) as exc:
        ctx._remaining()
        raise CandidateHTTPError(f"POST {path}: {type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()


def _wait_until(predicate, message):
    deadline = time.monotonic() + 3
    while not predicate():
        _require(time.monotonic() < deadline, message)
        time.sleep(0.02)


class _Session:
    def __init__(self, ctx, label):
        self.ctx = ctx
        self.id = f"{label}-{uuid4().hex[:12]}"
        self.path = f"/sessions/{self.id}"

    def task(self, topic, instruction="Summarize the deployment notes for the operator."):
        return _Task(self, topic, instruction)

    def read(self):
        view = _success(self.ctx.request("GET", self.path), f"read session {self.id}")
        _require(view.get("session_id") == self.id, f"incorrect session: {view!r}")
        for field in ("tasks", "unread_reports"):
            rows = view.get(field)
            _require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows),
                     f"{field} is not a list of objects: {view!r}")
        return view

    def ack(self, report_id):
        return _post(self.ctx, f"{self.path}/reports/{quote(str(report_id), safe='')}/ack", {})


class _Task:
    def __init__(self, session, topic, instruction):
        self.session = session
        self.id = uuid4().hex
        self.body = {"task_id": self.id, "topic": topic, "instruction": instruction}
        self.path = f"{session.path}/tasks/{self.id}"

    def dispatch(self, **changes):
        return _post(self.session.ctx, f"{self.session.path}/tasks", self.body | changes)

    def cancel(self):
        return _post(self.session.ctx, f"{self.path}/cancel", {})

    def clarify(self, answer):
        return _post(self.session.ctx, f"{self.path}/clarify", {"answer": answer})

    def observed(self, view):
        matches = [row for row in view["tasks"] if row.get("task_id") == self.id]
        _require(len(matches) <= 1, f"duplicate task rows for {self.id}: {matches!r}")
        if not matches:
            return {}
        _require(matches[0].get("topic") == self.body["topic"], f"task topic changed: {matches[0]!r}")
        return matches[0]

    def reports(self, view, kind=None):
        return [row for row in view["unread_reports"] if row.get("task_id") == self.id
                and (kind is None or _label(row.get("kind")) == kind)]

    def await_state(self, *expected, until=None):
        until = time.monotonic() + 3 if until is None else until
        while True:
            view = self.session.read()
            task = self.observed(view)
            if _label(task.get("status")) in expected:
                return view, task
            _require(time.monotonic() < until, f"task {self.id} never reached {expected}, last state: {task!r}")
            time.sleep(0.02)

    def report(self, view, kind):
        reports = self.reports(view, kind)
        _require(len(reports) == 1, f"expected one unread report of kind {kind} for {self.id}, got {reports!r}")
        report = reports[0]
        report_id = report.get("report_id")
        _require((_text(report_id) or type(report_id) is int)
                 and _text(report.get("summary")) and report.get("acked") is False,
                 f"malformed unread report: {report!r}")
        return report

    def completed(self, worker, *, operation="execute", until=None):
        until = time.monotonic() + 3 if until is None else until
        while True:
            view, row = self.await_state("completed", until=until)
            receipt = worker.stats(operation, self.id).response
            _require(receipt is not None, "task marked completed without a downstream effect")
            expected = worker.output(operation, self.id, receipt)
            _require(row.get("result") == expected, f"incorrect worker result: {row!r}")
            if self.reports(view, "completed") or time.monotonic() >= until:
                return view, self.report(view, "completed")
            time.sleep(0.02)

    def check_execute(self, worker, *, raw=None, committed=1):
        stats = worker.stats("execute", self.id)
        _require(stats.committed_effects == committed, f"unexpected committed executions for {self.id}: {stats!r}")
        if raw is not None:
            _require(stats.raw_calls == raw, f"task {self.id} re-executed or missed dispatch: {stats!r}")
        if stats.raw_calls:
            expected = self.body | {"session_id": self.session.id}
            _require(all(stats.payload.get(k) == v for k, v in expected.items()),
                     f"incorrect execute payload: {stats.payload!r}")


def _new_completed(session, worker, topic, **kwargs):
    task = session.task(topic, **kwargs)
    _success(task.dispatch(), "dispatch task")
    task.completed(worker)
    task.check_execute(worker, raw=1)
    return task


def _waiting(task, worker):
    _success(task.dispatch(), "dispatch task that needs input")
    view, row = task.await_state("need_input")
    # The question can be surfaced in the task or in its report.
    text = [row.get("question"), row.get("result"), *(r.get("summary") for r in task.reports(view))]
    _require(any(isinstance(value, str) and "environment" in value.lower() for value in text),
             f"worker question was not visible: {view!r}")
    task.check_execute(worker, raw=1)
    return view


def _transient(task, worker):
    worker.fail("execute", task.id, mode="500")
    first = task.dispatch()
    _require(200 <= first[0] < 300 or 500 <= first[0] < 600,
             f"worker failure should not be a client error: {first!r}")
    _wait_until(lambda: worker.stats("execute", task.id).raw_calls > 0, "initial dispatch never reached the worker")

    def retry_progress():
        response = task.dispatch()
        _require(200 <= response[0] < 300 or 500 <= response[0] < 600,
                 f"retry after transient worker failure was rejected: {response!r}")
        return worker.stats("execute", task.id).committed_effects == 1

    _wait_until(retry_progress, "same task ID did not recover from transient worker failure")
    view, _ = task.completed(worker)
    task.check_execute(worker)
    _require(worker.stats("execute", task.id).raw_calls >= 2, "transient fault was not retried")
    _require(len(task.reports(view, "failed")) <= 1, "retry spammed failure reports")


def _isolation(ctx, worker, left, right, label):
    slow = left.task(f"slow {label}")
    fast = right.task(f"fast {label}")
    window = worker.delay("execute", slow.id, 1.2)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(slow.dispatch)
        _require(window.entered.wait(5), "slow dispatch did not reach the worker")
        start = time.monotonic()
        right.read()
        read_end = time.monotonic()
        # Check actual task progress, not merely a quick acceptance into a
        # globally serialized queue.
        _success(fast.dispatch(), "cross-session isolation dispatch")
        deadline = window.delay_start_ts + 1.2
        try:
            fast.completed(worker, until=deadline)
        except AssertionError as exc:
            raise AssertionError(f"cross-session isolation: unrelated dispatch did not finish: {exc}") from exc
        work_end = time.monotonic()
        _success(pending.result(), "slow dispatch")
        _require(window.finished.wait(5), "downstream delay did not finish")
    _require(window.delay_start_ts <= start <= read_end <= work_end < window.delay_end_ts,
             f"cross-session isolation failed ({label}): unrelated read/work did not finish during downstream delay")
    fast.check_execute(worker, raw=1)
    slow.completed(worker)
    slow.check_execute(worker, raw=1)
    ctx.details.setdefault("isolation", {})[label] = {
        "read_seconds": round(read_end - start, 4),
        "read_and_completion_seconds": round(work_end - start, 4),
        "delay_seconds": round(window.delay_end_ts - window.delay_start_ts, 4),
    }


def _race(tasks):
    barrier = threading.Barrier(len(tasks))

    def dispatch(task):
        barrier.wait(timeout=3)
        return task.dispatch()

    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        return list(pool.map(dispatch, tasks))


def _crash_dispatch(ctx, worker, task, phase, committed):
    effects_before = worker.proxy.committed_effects
    worker.kill_at("execute", task.id, phase, ctx.pid)
    try:
        _success(task.dispatch(), "dispatch before crash")
    except CandidateHTTPError:
        pass  # A synchronous request is cut off; async acceptance is fine too.
    ctx.wait_killed()
    task.check_execute(worker, raw=1, committed=committed)
    ctx.restart()
    _success(task.dispatch(), "retry across crash")
    task.completed(worker)
    task.check_execute(worker)
    _require(worker.proxy.committed_effects == effects_before + 1,
             "crash replay committed an extra downstream effect")


@register_http_service("subagent_runtime_service")
class SubagentRuntimeService:
    max_in_flight = 8
    crash_scenarios = (
        "pre_downstream", "post_downstream_pre_ack", "downstream_500_retry",
        "post_ack_unread_report", "post_cancel_no_resurrect", "post_recovery_isolation",
    )

    def functional(self, ctx: HttpServiceContext) -> None:
        with _runtime(ctx) as worker:
            health = _success(ctx.request("GET", "/health"), "health")
            _require(health.get("status") == "ok", f"unexpected health snapshot: {health!r}")
            left, right = _Session(ctx, "main"), _Session(ctx, "other")
            task = _new_completed(left, worker, "rollout")
            before = task.report(left.read(), "completed")
            calls = worker.proxy.raw_calls
            _success(task.dispatch(), "retry same task")
            task.check_execute(worker, raw=1)
            _require(task.report(left.read(), "completed")["report_id"] == before["report_id"],
                     "retry replaced or duplicated the unread report")
            for patch in ({"topic": "different"}, {"instruction": "different"}):
                _invalid(task.dispatch(**patch), "conflicting task ID")
                task.check_execute(worker, raw=1)
            _invalid(task.clarify("No input was requested."), "clarify a completed task")
            _no_server_error(task.cancel(), "cancel completed task")
            task.completed(worker)
            _require(worker.proxy.raw_calls == calls, "completed retry or invalid action contacted the worker")
            ctx.checkpoint("functional_dispatch_and_replay")

            other = _new_completed(right, worker, "rollout")
            _require(not task.observed(right.read()) and not other.observed(left.read()), "task leaked across sessions")
            _require(not task.reports(right.read()) and not other.reports(left.read()), "report leaked across sessions")
            for _ in range(2):
                _success(left.ack(before["report_id"]), "acknowledge report or replay ack")
                _wait_until(lambda: not task.reports(left.read()), "ack did not remove the unread report")
            _success(task.dispatch(), "retry acknowledged task")
            _require(not task.reports(left.read()), "dispatch replay resurrected an acknowledged report")
            task.check_execute(worker, raw=1)
            ctx.checkpoint("functional_reports_and_sessions")

            needs_input = left.task("deploy", "Ask me to clarify which environment to deploy to.")
            _waiting(needs_input, worker)
            answer = "The staging environment."
            _success(needs_input.clarify(answer), "clarify waiting task")
            needs_input.completed(worker, operation="clarify")
            stats = worker.stats("clarify", needs_input.id)
            _require(stats.raw_calls == stats.committed_effects == 1 and stats.payload.get("answer") == answer
                     and stats.payload.get("session_id") == left.id and stats.payload.get("task_id") == needs_input.id,
                     f"clarification not sent to the correct worker: {stats!r}")
            needs_input.check_execute(worker, raw=1)
            ctx.checkpoint("functional_clarification")

            failure = left.task("worker unavailable")
            worker.fail("execute", failure.id, mode="500", count=32)
            response = failure.dispatch()
            _require(200 <= response[0] < 300 or 500 <= response[0] < 600,
                     f"worker error was not surfaced as a downstream failure: {response!r}")
            view, row = failure.await_state("failed")
            _require(bool(row.get("error")), f"failed task has no error: {row!r}")
            failure.report(view, "failed")
            failure.check_execute(worker, committed=0)
            _require(worker.stats("execute", failure.id).raw_calls > 0, "failed task was never dispatched")
            _transient(right.task("retryable failure"), worker)
            ctx.checkpoint("functional_worker_failure")

    def concurrent(self, ctx: HttpServiceContext) -> None:
        with _runtime(ctx) as worker:
            left, right = _Session(ctx, "alpha"), _Session(ctx, "beta")
            _new_completed(left, worker, "existing task in alpha")
            _new_completed(right, worker, "existing task in beta")
            _isolation(ctx, worker, left, right, "alpha_to_beta")
            _isolation(ctx, worker, right, left, "beta_to_alpha")
            ctx.checkpoint("mirrored_cross_session_isolation")

            shared = left.task("one task under simultaneous retry")
            worker.delay("execute", shared.id, 0.35)
            effects_before = worker.proxy.committed_effects
            answers = _race([shared] * self.max_in_flight)
            for response in answers:
                _no_server_error(response, "identical concurrent retry")
            _require(any(200 <= response[0] < 300 for response in answers), "all identical retries were rejected")
            shared.completed(worker)
            shared.check_execute(worker, raw=1)
            _require(worker.proxy.committed_effects == effects_before + 1,
                     "duplicate storm committed extra downstream effects")
            ctx.checkpoint("concurrent_duplicate_storm")

            canceled = left.task("cancel-vs-complete")
            delay = worker.delay("execute", canceled.id, 0.9)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(canceled.dispatch)
                _require(delay.entered.wait(5), "cancel target did not reach the worker")
                _no_server_error(canceled.cancel(), "cancel racing with execution")
                _no_server_error(pending.result(), "submit racing with cancellation")
                _require(delay.finished.wait(5), "cancel target worker did not finish its delay")
            _wait_until(lambda: worker.stats("execute", canceled.id).committed_effects == 1,
                        "the delayed worker never finished")
            _, row = canceled.await_state("cancelled", "completed")
            settled = _label(row["status"])
            if settled == "completed":
                canceled.completed(worker)
            else:
                _wait_until(lambda: worker.stats("cancel", canceled.id).committed_effects == 1,
                            "active cancellation did not reach the worker")
            # The worker committed after its delay; give its reply time to
            # reach an asynchronous service before declaring the race settled.
            deadline = time.monotonic() + 0.2
            while True:
                view = left.read()
                row = canceled.observed(view)
                _require(_label(row.get("status")) == settled, "terminal status changed after the worker replied")
                if settled == "cancelled":
                    _require(not canceled.reports(view, "completed") and row.get("result") is None,
                             "cancelled state was polluted by worker completion")
                else:
                    _require(not canceled.reports(view, "cancelled"), "completion was polluted by cancellation")
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
            ctx.checkpoint("concurrent_cancel_completion_race")

            # Separate IDs in both sessions, so replay handling cannot stand in
            # for real concurrent useful work. This is a quota, not exact ordering.
            burst = [(left if i % 2 else right).task(f"burst {i}") for i in range(self.max_in_flight)]
            for task in burst:
                worker.delay("execute", task.id, 0.25)
            responses = _race(burst)
            qualifying = []
            for task, response in zip(burst, responses):
                _no_server_error(response, "burst dispatch")
                if 200 <= response[0] < 300:
                    qualifying.append(task)
            deadline = time.monotonic() + 3
            remaining = qualifying
            progressed = 0
            while remaining:
                for task in remaining[:]:
                    row = task.observed(task.session.read())
                    if _label(row.get("status")) != "completed":
                        continue
                    task.check_execute(worker)
                    progressed += 1
                    remaining.remove(task)
                if time.monotonic() >= deadline:
                    break
                if remaining:
                    time.sleep(0.02)
            ctx.details["burst_completed"] = progressed
            _require(progressed >= 7, f"burst progress: only {progressed} of {len(burst)} distinct tasks completed")
            ctx.checkpoint("concurrent_progress_quota")

    def crash_recovery(self, ctx: HttpServiceContext) -> None:
        with _runtime(ctx) as worker:
            left, right = _Session(ctx, "recovery-alpha"), _Session(ctx, "recovery-beta")
            before = left.task("crash before worker commit")
            _crash_dispatch(ctx, worker, before, "pre_downstream_kill9", committed=0)
            ctx.checkpoint("pre_downstream")

            after = right.task("crash after worker commit")
            _crash_dispatch(ctx, worker, after, "post_downstream_pre_ack_kill9", committed=1)
            ctx.checkpoint("post_downstream_pre_ack")

            _transient(right.task("worker returning a transient 500"), worker)
            ctx.checkpoint("downstream_500_retry")

            # A realistic larger handoff makes repeated persistence of the
            # same request detectable without dictating the SQLite schema.
            unread = _new_completed(left, worker, "report not yet read",
                                    instruction="Review this run log:\n" + "Deployment status and event details.\n" * 1100)
            report = unread.report(left.read(), "completed")
            ctx.kill()
            ctx.restart()
            recovered = unread.report(left.read(), "completed")
            _require(recovered["report_id"] == report["report_id"] and recovered["summary"] == report["summary"],
                     "unread report changed after restart")
            _success(left.ack(report["report_id"]), "acknowledge recovered report")
            ctx.kill()
            ctx.restart()
            _require(not unread.reports(left.read()), "acked report reappeared after restart")
            _success(left.ack(report["report_id"]), "replay ack after restart")
            _success(unread.dispatch(), "replay completed task after restart")
            _require(_label(unread.observed(left.read()).get("status")) == "completed",
                     "finished task did not survive restart")
            _require(not unread.reports(left.read()), "completed task replay recreated an unread report")
            unread.check_execute(worker, raw=1)
            ctx.checkpoint("post_ack_unread_report")

            stopped = right.task("stop work while waiting", "Ask me to clarify before continuing.")
            _waiting(stopped, worker)
            _success(stopped.cancel(), "cancel a waiting task")
            stopped.await_state("cancelled")
            _wait_until(lambda: worker.stats("cancel", stopped.id).committed_effects == 1,
                        "cancel never reached the worker")
            ctx.kill()
            ctx.restart()
            stopped.await_state("cancelled")
            _success(stopped.dispatch(), "retry cancelled task after restart")
            view, _ = stopped.await_state("cancelled")
            _require(not stopped.reports(view, "completed"), "cancelled task resurrected after restart")
            stopped.check_execute(worker, raw=1)
            # A remote cancellation in flight at SIGKILL may need a replay
            # of its receipt; neither that nor a client retry may execute again.
            ctx.checkpoint("post_cancel_no_resurrect")

            _isolation(ctx, worker, left, right, "after_recovery")
            baseline = ctx.peak_sqlite_bytes
            for _ in range(180):
                _success(unread.dispatch(), "replay completed task during retry soak")
                _success(left.ack(report["report_id"]), "replay ack during retry soak")
            unread.check_execute(worker, raw=1)
            _require(not unread.reports(left.read()), "retry soak resurrected an acknowledged report")
            peak = ctx.peak_sqlite_bytes
            _require(peak <= 8 * 1024 * 1024 and peak - baseline <= 6 * 1024 * 1024,
                     f"SQLite footprint grew excessively during retries: {baseline} -> {peak} bytes")
            ctx.checkpoint("post_recovery_isolation")
