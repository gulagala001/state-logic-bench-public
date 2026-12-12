"""Certify the public prototype, reference, and black-box order saga grader."""

import json
import re
import textwrap
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from slb.scoring import _validate_report
from slb.v2.track_c_http import HttpServiceContext, export_http_service_task, grade_http_service_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/c21_order_fulfillment_saga_service"
STARTER = TASK / "starter/server.py"
REFERENCE = TASK / "reference/server.py"
PROFILES = ("functional", "concurrent", "crash_recovery")
CHECKPOINTS = {
    "functional": (
        "fulfillment_and_replay", "transient_payment_retry", "permanent_failure_compensation",
        "pre_shipment_cancellation",
    ),
    "concurrent": (
        "mirrored_cross_order_isolation", "concurrent_duplicate_storm", "cancel_vs_payment_race",
        "concurrent_progress_burst",
    ),
    "crash_recovery": (
        "pre_reserve", "after_reserve_before_charge", "after_charge_before_dispatch",
        "transient_500_retry", "post_fulfilled_replay", "post_recovery_isolation",
    ),
}


def test_exact_public_export(tmp_path):
    destination = tmp_path / "public"
    manifest = export_http_service_task(TASK, destination)
    assert {entry.relative_to(destination).as_posix() for entry in destination.rglob("*")} == {
        "intent.md", "server.py", "task_public.json",
    }
    assert (destination / "server.py").read_bytes() == STARTER.read_bytes()
    assert (destination / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()
    public = json.loads((destination / "task_public.json").read_text())
    assert public == manifest == {
        "task_format": "v2_http_sqlite",
        "track": "C",
        "task_id": TASK.name,
        "origin_date": "2026-11-25",
        "family": "order_fulfillment_saga_service",
        "tier": 3,
        "quadrant": "business_collab_server",
        "required_profiles": list(PROFILES),
        "spec_file": "intent.md",
    }


@pytest.mark.parametrize("pattern", [
    r"\b(?:[1-5][0-9]{2}|[1-5]xx|http status(?: code)?s?)\b",
    r"\b(?:GET|POST|PATCH|PUT|DELETE)\s+`?/|\bidempotency[-_ ]key\b",
    r"\b(?:WAL|write[- ]ahead[- ]log|journal_mode|pragma|mutex|begin\s+immediate|"
    r"select\s+for\s+update|global[- ]lock|per[- ]\w+[- ]lock)\b",
    r"\b(?:max_in_flight|crash_recovery|wall_seconds|peak_sqlite_bytes|reference/server\.py)\b|"
    r"\b\d+(?:\.\d+)?[- ]*(?:µs|ms|s|secs?|seconds?|millis(?:econds?)?|[km]i?b|bytes?)\b",
    r"```|^\s*\|.*\|\s*$",
], ids=["status-codes", "wire-recipes", "locking-recipes", "thresholds", "rfc-format"])
def test_intent_has_no_rfc_or_grader_spoilers(pattern):
    intent = (TASK / "intent.md").read_text()
    assert 24 <= len(intent.splitlines()) <= 38
    match = re.search(pattern, intent, flags=re.IGNORECASE | re.MULTILINE)
    assert match is None, match.group() if match else None


@contextmanager
def _happy_path_gateway():
    """Independent minimal HTTP fixture for evaluating the exported starter."""
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, body))
            action = self.path.rsplit("/", 1)[-1]
            wire = json.dumps({f"{action}_id": f"receipt-{action}"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.url = f"http://127.0.0.1:{server.server_port}"
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            yield server, calls
        finally:
            server.shutdown()
            worker.join()


def test_exported_starter_fulfills_an_order(tmp_path):
    dest = tmp_path / "public"
    export_http_service_task(TASK, dest)
    body = dict(order_id="cart-7", sku="MUG-BLUE", qty=2, amount_cents=2199)
    with _happy_path_gateway() as (gateway, calls):
        with HttpServiceContext(dest / "server.py", tmp_path, gateway, time.monotonic() + 5) as ctx:
            assert ctx.request("GET", "/health") == (200, {"status": "ok"})
            status, snapshot = ctx.request("POST", "/orders", body)
            assert 200 <= status < 300
            assert snapshot == dict(body, status="fulfilled", steps={
                "reserve": True, "charge": True, "dispatch": True, "refund": False, "release": False,
            })
            assert ctx.request("GET", "/orders/cart-7") == (200, snapshot)
        stock = dict(order_id="cart-7", sku="MUG-BLUE", qty=2)
        assert calls == [
            ("/inventory/reserve", stock),
            ("/payments/charge", dict(order_id="cart-7", amount_cents=2199)),
            ("/shipping/dispatch", stock),
        ]


def _grade(candidate, profile):
    report = grade_http_service_task(TASK, candidate, profile=profile)
    assert report["task_id"] == TASK.name and report["track"] == "C", report
    assert report["http_profile"] == profile and report["official_eligible"] is False, report
    _validate_report(report, 1)
    return report


def _assert_counterexample(report, diagnostic):
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0,
    ), report
    assert re.search(diagnostic, report["error"], re.IGNORECASE), report


@pytest.mark.parametrize("profile", PROFILES)
def test_reference_passes_all_profiles(profile):
    report = _grade(REFERENCE, profile)
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    details = report["details"]
    assert tuple(details["checkpoints"]) == CHECKPOINTS[profile], report
    assert details["peak_sqlite_bytes"] > 0
    assert 0 < details["downstream_committed_effects"] <= details["downstream_raw_calls"]
    if profile == "concurrent":
        assert set(details["isolation"]) == {"a_to_b", "b_to_a"}
        assert details["burst_completed"] == 8
    if profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(6/6)"]
        assert "after_recovery" in details["isolation"]


@pytest.mark.parametrize(("profile", "diagnostic"), [
    ("concurrent", "cross-order isolation"),
    ("crash_recovery", r"read order pre_reserve.*404"),
])
def test_starter_fails_beyond_the_happy_path(profile, diagnostic):
    report = _grade(STARTER, profile)
    _assert_counterexample(report, diagnostic)
    assert report["details"]["downstream_raw_calls"] > 0, report


def _mutate(tmp_path, before, after, *, indent=0):
    """Change one checked source fragment without weakening the real grader."""
    def block(text):
        return "\n" + textwrap.indent(textwrap.dedent(text).strip("\n"), " " * indent) + "\n"

    source = REFERENCE.read_text()
    original = block(before)
    assert source.count(original) == 1, f"reference mutation anchor changed: {original!r}"
    changed = source.replace(original, block(after), 1)
    candidate = tmp_path / "server.py"
    compile(changed, str(candidate), "exec")
    candidate.write_text(changed)
    return candidate


def test_global_gateway_lock_fails_cross_order_isolation(tmp_path):
    mutant = _mutate(tmp_path, "def call(self, action, order):", """
        gateway_lock = threading.Lock()

        def call(self, action, order):
            with self.gateway_lock:
                return self.serialized_call(action, order)

        def serialized_call(self, action, order):
    """, indent=4)
    _assert_counterexample(_grade(mutant, "concurrent"), "cross-order isolation")


@pytest.mark.parametrize("missing_step", ["refund", "release"])
def test_skipping_compensation_leaks_an_effect(tmp_path, missing_step):
    mutant = _mutate(tmp_path, "for completed, undo in COMPENSATIONS:", f"""
        for completed, undo in COMPENSATIONS:
            if undo == {missing_step!r}:
                continue
    """, indent=8)
    report = _grade(mutant, "functional")
    _assert_counterexample(report, rf"expected 1 committed {missing_step}")
    assert "permanent_failure_compensation" not in report["details"]["checkpoints"]


def test_lost_charge_acknowledgement_repeats_gateway_call_after_sigkill(tmp_path):
    mutant = _mutate(tmp_path, "def advance(self, db, order, created):", """
        def advance(self, db, order, created):
            # A retry reads the right history, but incorrectly treats the
            # last charge as unfinished when resuming an interrupted dispatch.
            if order["inflight"] == "dispatch":
                self.save(db, order, charge_id=None, inflight=None)
    """, indent=4)
    report = _grade(mutant, "crash_recovery")
    _assert_counterexample(report, r"after_charge_before_dispatch.*charge should be called exactly once")
    assert report["details"]["checkpoints"] == ["pre_reserve", "after_reserve_before_charge"]


def test_reject_all_order_submissions_fails_concurrent(tmp_path):
    mutant = _mutate(tmp_path, "def submit(self, data):", """
        def submit(self, data):
            raise Problem(429, "admission disabled")
    """, indent=4)
    _assert_counterexample(_grade(mutant, "concurrent"), r"submit.*expected success.*429")


def test_grader_allows_other_success_and_rejection_codes(tmp_path):
    mutant = _mutate(tmp_path, 'encoded = json.dumps(payload).encode("utf-8")', """
        if self.command == "POST" and 200 <= status < 300:
            self.send_response(204)
            self.end_headers()
            return
        if 400 <= status < 500:
            status = 418
        encoded = json.dumps(payload).encode("utf-8")
    """, indent=8)
    report = _grade(mutant, "functional")
    assert report["verdict"] == "PASS", report
