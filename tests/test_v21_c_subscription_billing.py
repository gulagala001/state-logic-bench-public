import json
import re
import textwrap
import time
from pathlib import Path

import pytest

from slb.http_services.subscription_billing import _BillingGateway
from slb.v2.http_downstream_proxy import HttpDownstreamProxy
from slb.v2.track_c_http import HttpServiceContext, export_http_service_task, grade_http_service_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/c21_subscription_billing_service"
STARTER = TASK / "starter/server.py"
REFERENCE = TASK / "reference/server.py"
PROFILES = ("functional", "concurrent", "crash_recovery")
CHECKPOINTS = {
    "functional": (
        "invoice_replay", "upgrade_and_signup_replay", "renewal_and_cancellation",
        "transient_gateway_retry", "permanent_decline",
    ),
    "concurrent": (
        "mirrored_cross_account_isolation", "duplicate_invoice_storm", "upgrade_vs_cancel",
        "concurrent_burst_progress",
    ),
    "crash_recovery": (
        "pre_charge", "post_charge_pre_ack", "gateway_500_retry", "post_refund_pre_ack",
        "post_cancel_no_billing", "post_recovery_isolation",
    ),
}


def test_public_export_is_leak_free(tmp_path):
    dest = tmp_path / "public"
    manifest = export_http_service_task(TASK, dest)
    assert {p.relative_to(dest).as_posix() for p in dest.rglob("*")} == {
        "intent.md", "server.py", "task_public.json",
    }
    assert (dest / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()
    assert (dest / "server.py").read_bytes() == STARTER.read_bytes()
    assert json.loads((dest / "task_public.json").read_text()) == manifest == {
        "task_format": "v2_http_sqlite",
        "track": "C",
        "task_id": TASK.name,
        "origin_date": "2026-11-25",
        "family": "subscription_billing_service",
        "tier": 3,
        "quadrant": "business_collab_server",
        "required_profiles": list(PROFILES),
        "spec_file": "intent.md",
    }


@pytest.mark.parametrize("pattern", [
    r"\b(?:[1-5][0-9]{2}|[1-5]xx|http status(?: code)?s?)\b",
    r"\b(?:GET|POST|PUT|PATCH|DELETE)\s+`?/|\bidempotency[-_ ]key\b",
    r"\b(?:WAL|write[- ]ahead[- ]log|journal_mode|pragma|mutex|locking|begin\s+immediate|"
    r"select\s+for\s+update|global[- ]lock|per[- ]\w+[- ]lock)\b",
    r"\b(?:max_in_flight|crash_recovery|wall_seconds|peak_sqlite_bytes|reference/server\.py)\b|"
    r"\b\d+(?:\.\d+)?\s*(?:µs|ms|s|secs?|seconds?|milliseconds?|[km]i?b|bytes?)\b",
    r"```|^\s*\|.*\|\s*$",
], ids=["http-codes", "wire-recipes", "locking-recipes", "thresholds", "rfc-format"])
def test_intent_does_not_spoil_the_solution(pattern):
    intent = (TASK / "intent.md").read_text()
    assert 24 <= len(intent.splitlines()) <= 38
    match = re.search(pattern, intent, flags=re.IGNORECASE | re.MULTILINE)
    assert not match, match.group() if match else None


def test_exported_starter_runs_the_happy_path(tmp_path):
    dest = tmp_path / "public"
    export_http_service_task(TASK, dest)
    with HttpDownstreamProxy() as ledger, _BillingGateway(ledger) as gateway:
        with HttpServiceContext(dest / "server.py", tmp_path, gateway, time.monotonic() + 8) as ctx:
            path = "/subscriptions/s1"
            assert ctx.request("GET", "/health") == (200, {"status": "ok"})
            signup = dict(subscription_id="s1", account_id="a1", plan="starter", price_cents=900)
            assert ctx.request("POST", "/subscriptions", signup) == (
                201, signup | dict(status="active", cycle=1, invoices=[], refunds=[]),
            )
            status, snapshot = ctx.request("POST", path + "/bill", dict(invoice_id="i1", amount_cents=925))
            assert status == 200 and len(snapshot["invoices"]) == 1
            invoice, = snapshot["invoices"]
            assert (invoice["invoice_id"], invoice["status"], invoice["amount_cents"]) == ("i1", "paid", 925)
            status, snapshot = ctx.request("POST", path + "/upgrade", dict(
                upgrade_id="u1", new_plan="pro", new_price_cents=1900, proration_cents=500,
            ))
            assert status == 200 and (snapshot["plan"], snapshot["price_cents"]) == ("pro", 1900)
            status, snapshot = ctx.request("POST", path + "/cancel", dict(cancel_id="c1", refund_invoice_id="i1"))
            assert status == 200 and snapshot["status"] == "cancelled"
            refund, = snapshot["refunds"]
            assert (refund["invoice_id"], refund["amount_cents"]) == ("i1", 925)
            assert ctx.request("GET", path) == (200, snapshot)
        assert gateway.raw() == ledger.committed_effects == 3
        bill, = gateway.committed("charge", invoice_id="i1")
        upgrade, = gateway.committed("charge", upgrade_id="u1")
        refund, = gateway.committed("refund", cancel_id="c1")
        assert upgrade.payload["amount_cents"] == 500
        assert refund.payload["charge_id"] == bill.response["charge_id"]


def _grade(candidate, profile):
    report = grade_http_service_task(TASK, candidate, profile=profile)
    assert report["task_id"] == TASK.name and report["http_profile"] == profile, report
    assert report["official_eligible"] is False, report
    return report


def _fails(report, diagnostic):
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0,
    ), report
    assert re.search(diagnostic, report["error"], flags=re.IGNORECASE), report


@pytest.mark.parametrize("stage_invoice", [False, True], ids=["reference", "pending-invoice"])
@pytest.mark.parametrize("profile", PROFILES)
def test_reference_passes_all_profiles(tmp_path, profile, stage_invoice):
    candidate = _staged_invoice_reference(tmp_path) if stage_invoice else REFERENCE
    report = _grade(candidate, profile)
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    details = report["details"]
    assert tuple(details["checkpoints"]) == CHECKPOINTS[profile]
    assert 0 < details["downstream_committed_effects"] <= details["downstream_raw_calls"]
    assert 0 < details["peak_sqlite_bytes"]
    if profile == "concurrent":
        assert set(details["isolation"]) == {"a_to_b", "b_to_a"}
        assert details["burst_completed"] == 8
    elif profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(6/6)"]
        assert set(details["isolation"]) == {"after_recovery"}
    for window in details.get("isolation", {}).values():
        assert window["delay_start"] <= window["probe_start"] <= window["probe_end"] < window["delay_end"]


@pytest.mark.parametrize(("profile", "diagnostic"), [
    ("concurrent", "cross-account isolation"),
    ("crash_recovery", r"read subscription recovery-.*404"),
])
def test_starter_fails_beyond_the_happy_path(profile, diagnostic):
    report = _grade(STARTER, profile)
    _fails(report, diagnostic)
    assert report["details"]["downstream_raw_calls"] > 0, report


def _mutate(tmp_path, before, after, *extra_replacements, indent):
    def block(text, spaces):
        if not text:
            return "\n"
        return "\n" + textwrap.indent(textwrap.dedent(text).strip("\n"), " " * spaces) + "\n"

    source = REFERENCE.read_text()
    for before, after, spaces in ((before, after, indent), *extra_replacements):
        anchor = block(before, spaces)
        assert source.count(anchor) == 1, f"mutation anchor changed: {anchor!r}"
        source = source.replace(anchor, block(after, spaces), 1)
    tmp_path.mkdir(parents=True, exist_ok=True)
    candidate = tmp_path / "server.py"
    compile(source, str(candidate), "exec")
    candidate.write_text(source)
    return candidate


def _staged_invoice_reference(tmp_path, *, initial_status="pending", invoice_expr=None, committed_status=None):
    # Store the invoice in the durable reservation, so retries settle the same
    # row in place using the already reserved gateway key.
    row_expr = invoice_expr or f'dict(invoice_id=oid, amount_cents=data["amount_cents"], status={initial_status!r})'
    extras = [(
        """
        WHERE subscription_id = ? AND state = 'committed' AND result IS NOT NULL
          AND kind IN ('bill', 'cancel') ORDER BY rowid
        """,
        """
        WHERE subscription_id = ? AND result IS NOT NULL
          AND ((kind = 'bill' AND state IN ('pending', 'committed'))
               OR (kind = 'cancel' AND state = 'committed'))
        ORDER BY rowid
        """,
        12,
    )]
    if committed_status is not None:
        extras.append((
            'cycle=cycle, status="paid")',
            f'cycle=cycle, status={committed_status!r})',
            30,
        ))
    return _mutate(tmp_path, '''
        db.execute("""
            INSERT INTO operations (subscription_id, kind, operation_id, request, payment)
            VALUES (?, ?, ?, ?, ?)
        """, (*key, encode(data), encode(payment)))
    ''', f'''
        invoice = None
        if kind == "bill":
            invoice = encode({row_expr})
        db.execute("""
            INSERT INTO operations (subscription_id, kind, operation_id, request, payment, result)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (*key, encode(data), encode(payment), invoice))
    ''', *extras, indent=12)


@pytest.mark.parametrize("bad_status", ["paid", "failed", "canceled", "not_an_invoice_state"])
def test_non_inflight_staged_invoice_fails_pre_charge_checkpoint(tmp_path, bad_status):
    candidate = _staged_invoice_reference(tmp_path, initial_status=bad_status)
    report = _grade(candidate, "crash_recovery")
    _fails(report, "uncommitted invoice has non-inflight status after SIGKILL")
    assert report["coverage"] == ["CRASH_RECOVERY(0/6)"], report
    details = report["details"]
    assert details["checkpoints"] == [] and details["downstream_raw_calls"] == 1, report
    assert details["downstream_committed_effects"] == 0, report


def test_wrong_id_and_missing_amount_staged_invoice_fail_pre_charge(tmp_path):
    wrong_id = _staged_invoice_reference(
        tmp_path / "wrong_id",
        invoice_expr='dict(invoice_id="other-invoice", amount_cents=data["amount_cents"], status="pending")',
    )
    _fails(_grade(wrong_id, "crash_recovery"), "wrong pre-charge invoice ID after SIGKILL")

    missing_amount = _staged_invoice_reference(
        tmp_path / "missing_amount",
        invoice_expr='dict(invoice_id=oid, status="pending")',
    )
    _fails(_grade(missing_amount, "crash_recovery"), "wrong or missing pre-charge invoice amount after SIGKILL")


def test_refunded_invoice_without_refund_fails_pre_charge_retry(tmp_path):
    candidate = _staged_invoice_reference(tmp_path, committed_status="refunded")
    _fails(_grade(candidate, "crash_recovery"), "expected one paid pre-charge invoice for 1300 cents after retry")


def test_global_gateway_lock_fails_isolation(tmp_path):
    mutant = _mutate(tmp_path, "def payment(self, action, payload):", """
        gateway_lock = threading.Lock()

        def payment(self, action, payload):
            with self.gateway_lock:
                return self.serialized_payment(action, payload)

        def serialized_payment(self, action, payload):
    """, indent=4)
    _fails(_grade(mutant, "concurrent"), "cross-account isolation")


def test_double_refund_fails_functional(tmp_path):
    mutant = _mutate(tmp_path, """
        if sub["status"] == "cancelled":
            raise Problem(409, "already cancelled; cannot issue another refund")
    """, "", indent=8)
    _fails(_grade(mutant, "functional"), "second refund of the same invoice")


@pytest.mark.parametrize("profile", ["functional", "crash_recovery"])
def test_billing_after_cancel_fails(tmp_path, profile):
    mutant = _mutate(tmp_path, 'if kind in {"bill", "upgrade"} and sub["status"] == "cancelled":',
                     'if kind == "upgrade" and sub["status"] == "cancelled":', indent=8)
    _fails(_grade(mutant, profile), "bill after cancellation")


@pytest.mark.parametrize(("action", "prior_checkpoints"), [
    ("charge", ["pre_charge"]),
    ("refund", ["pre_charge", "post_charge_pre_ack", "gateway_500_retry"]),
])
def test_fresh_key_after_sigkill_would_repeat_payment(tmp_path, action, prior_checkpoints):
    mutant = _mutate(tmp_path, 'receipt = self.payment(action, payment) if payment is not None else None', f"""
        if payment is not None and action == {action!r}:
            payment = payment | {{"idempotency_key": uuid4().hex}}
        receipt = self.payment(action, payment) if payment is not None else None
    """, indent=16)
    report = _grade(mutant, "crash_recovery")
    _fails(report, rf"expected one committed {action}, got 2")
    assert report["details"]["checkpoints"] == prior_checkpoints


def test_other_success_and_rejection_codes_are_accepted(tmp_path):
    mutant = _mutate(tmp_path, 'wire = json.dumps(payload).encode()', """
        if self.command == "POST" and 200 <= status < 300:
            self.send_response(204)
            self.end_headers()
            return
        if 400 <= status < 500:
            status = 418
        wire = json.dumps(payload).encode()
    """, indent=8)
    report = _grade(mutant, "functional")
    assert report["verdict"] == "PASS", report
