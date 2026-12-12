"""Offline Track C certification (real Node workers, process signals, and acquirer I/O)."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, summarize_reports
from slb.v2.track_c_program import ProgramServiceTaskBundle, grade_program_service_task

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/c23_ts_payment_outbox_reconciler_daemon"
REFERENCE = TASK / "reference"
PROFILES = ("functional", "concurrent", "crash_recovery")
CRASH = ("A_committed_reply_lost", "B_killed_before_dispatch", "C_frozen_owner_returns", "D_outage_backlog")


@pytest.fixture(scope="module", autouse=True)
def node24():
    assert shutil.which("node"), "Node 24 is required on PATH"
    version = subprocess.check_output(["node", "--version"], text=True, timeout=10).strip()
    assert version.startswith("v24."), f"expected Node 24, got {version}"


def _grade(candidate, profile):
    report = grade_program_service_task(TASK, candidate, profile=profile)
    assert report["program_profile"] == profile
    assert report["official_eligible"] is False
    return report


@pytest.fixture(scope="module")
def reference_reports():
    return {profile: _grade(REFERENCE, profile) for profile in PROFILES}


@pytest.fixture(scope="module")
def starter_report():
    return _grade(TASK / "starter", "functional")


def test_metadata_registry_and_exact_export_allowlist(tmp_path):
    task = ProgramServiceTaskBundle.load(TASK)
    assert (task.task_id, task.task_format, task.track, task.language) == (TASK.name, "v2_cli_daemon", "C", "typescript")
    assert (task.tier, task.quadrant, task.origin_date) == (3, "business_collab_server", "2026-11-27")
    assert task.required_profiles == PROFILES
    assert get_program_service(task.program_service_spec).crash_scenarios == CRASH
    assert 20 <= len((TASK / "intent.md").read_text().splitlines()) <= 28

    dest = tmp_path / "contestant"
    run = subprocess.run([str(Path(sys.executable).with_name("slb")), "export", "--task", str(TASK),
                          "--track", "C", "--out", str(dest)], cwd=ROOT, capture_output=True, text=True,
                         check=True, timeout=15)
    assert json.loads(run.stdout)
    assert {p.name for p in dest.iterdir()} == {TASK.name}
    dest = dest / TASK.name
    task_public = json.loads((dest / "task_public.json").read_text())
    assert task_public == {
        "task_format": "v2_cli_daemon", "track": "C", "language": "typescript", "task_id": TASK.name,
        "tier": 3, "quadrant": "business_collab_server", "origin_date": "2026-11-27",
        "family": "payment_outbox_reconciler", "required_profiles": list(PROFILES), "spec_file": "intent.md",
    }
    starters = {"cli.ts", "ledger.ts", "worker.ts", "gateway_client.ts"}
    assert {p.relative_to(dest).as_posix() for p in dest.rglob("*")} == starters | {"intent.md", "task_public.json"}
    for name in starters:
        assert (dest / name).read_bytes() == (TASK / "starter" / name).read_bytes()
    assert (dest / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()


@pytest.mark.parametrize("profile,coverage", [
    ("functional", "SAMPLED(4)"), ("concurrent", "CONCURRENT_SAMPLED(2,max_in_flight=8)"),
    ("crash_recovery", "CRASH_RECOVERY(4/4)"),
])
@pytest.mark.parametrize("implementation", ["reference", "fast-retry"])
def test_reference_passes_profile(reference_reports, profile, coverage, implementation, tmp_path):
    if implementation == "fast-retry":
        # Use the same lookup and stable gateway key on every dispatch, but
        # make an explicit 503 immediately eligible for the next worker poll.
        candidate = _mutate(tmp_path,
                            ("worker.ts", "await sleep(40)", "await sleep(5)"),
                            ("worker.ts", "Date.now() + delay",
                             'Date.now() + (error instanceof Error && error.message === "Gateway HTTP 503" ? 0 : delay)'))
        report = _grade(candidate, profile)
    else:
        report = reference_reports[profile]
    assert (report["verdict"], report["score"], report["termination_reason"]) == ("PASS", 1, "COMPLETED"), report
    assert report["coverage"] == [coverage]
    if profile == "crash_recovery":
        assert report["details"]["checkpoints"] == list(CRASH)
        if implementation == "fast-retry":
            interruption, = report["details"]["interruptions"]["D_outage_backlog"]
            assert interruption["unavailable_posts"] >= 1, interruption
        signals = {case: [event["signal"] for event in events]
                   for case, events in report["details"]["interruptions"].items()}
        assert signals == dict(zip(CRASH, (["SIGKILL"], ["SIGKILL"], ["SIGSTOP", "SIGCONT"], ["SIGKILL"]), strict=True))


def _counterexample(report, message):
    assert (report["verdict"], report["score"], report["termination_reason"]) == ("FAIL", 0, "COUNTEREXAMPLE_FOUND"), report
    assert message in report["error"], report


def test_starter_settles_normal_charge_but_leaves_ambiguous_charge_stuck(starter_report):
    assert (starter_report["verdict"], starter_report["score"], starter_report["termination_reason"]) == (
        "FAIL",
        0,
        "COUNTEREXAMPLE_FOUND",
    ), starter_report
    # Starter writes ledger.json non-atomically while polling, so on slow CI runners the
    # ambiguous-charge `get` can either time out stuck or read a torn JSON write.
    assert (
        "ambiguous charge: did not converge to charged" in starter_report["error"]
        or ("web order/é 408" in starter_report["error"] and "Unexpected end of JSON input" in starter_report["error"])
    ), starter_report
    assert starter_report["details"]["checkpoints"] == ["queued_and_canceled", "normal_charge"]


def test_joint_score_requires_all_three_profiles(reference_reports, starter_report):
    reports = list(reference_reports.values())
    config = {"track_c_joint_profiles": DEFAULT_TRACK_C_JOINT_PROFILES}
    with pytest.raises(ValueError, match="missing required joint profile"):
        summarize_reports(reports[:-1], **config)
    summary = summarize_reports(reports, **config)["tracks"]["C"]
    assert summary["aggregation_mode"] == "joint_all_profiles"
    assert summary["required_profiles"] == list(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert summary["full_snapshot"]["micro_avg"] == summary["full_snapshot"]["family_macro_avg"] == 1.0
    assert summary["full_snapshot"]["task_count"] == 1
    with pytest.raises(ValueError, match="submission_sha256"):
        summarize_reports([starter_report, *reports[1:]], **config)
    starter = [starter_report, *(grade_program_service_task(TASK, TASK / "starter", profile=p) for p in PROFILES[1:])]
    veto = summarize_reports(starter, **config)["tracks"]["C"]["full_snapshot"]
    assert veto["micro_avg"] == 0.0 and veto["verdict_counts"]["FAIL"] == 1


def _mutate(tmp_path, *changes):
    tree = tmp_path / "candidate"
    shutil.copytree(REFERENCE, tree)
    for name, before, after in changes:
        path = tree / name
        source = path.read_text()
        assert source.count(before) == 1, (name, before)
        path.write_text(source.replace(before, after))
    return tree


def _crash_counterexample(candidate, index, message, signals):
    report = _grade(candidate, "crash_recovery")
    _counterexample(report, message)
    assert report["coverage"] == [f"CRASH_RECOVERY({index}/4)"]
    assert report["details"]["checkpoints"] == list(CRASH[:index])
    assert [event["signal"] for event in report["details"]["interruptions"][CRASH[index]]] == signals


UNSTABLE_KEY = ("gateway_client.ts", '`${operation}/${encodeURIComponent(reference)}`', 'crypto.randomUUID()')


def test_a_local_claim_without_external_reconciliation_double_debits_after_sigkill(tmp_path):
    candidate = _mutate(tmp_path, UNSTABLE_KEY, (
        "worker.ts", "if (!result && ledger.owns(claim, Date.now()))", "if (ledger.owns(claim, Date.now()))",
    ))
    _crash_counterexample(candidate, 0, "A after SIGKILL: acquirer must record each expected money movement exactly once", ["SIGKILL"])


def test_b_orphaned_order_can_look_up_but_never_dispatch_again(tmp_path):
    # An implementation may reconcile a booked charge, but wrongly treat an
    # orphan with no acquirer record as permanently ineligible for dispatch.
    candidate = _mutate(tmp_path, (
        "worker.ts", "if (!result && ledger.owns(claim, Date.now()))",
        "if (!result && claim.generation === 1 && ledger.owns(claim, Date.now()))",
    ))
    _crash_counterexample(candidate, 1, "B: orphaned order after pre-dispatch kill", ["SIGKILL"])


def test_concurrent_rejects_global_dispatch_lock_held_through_gateway_io(tmp_path):
    # Even between retries, globally reserve the dispatch slot for the first
    # unresolved order. The only order allowed to recover is the slot owner.
    candidate = _mutate(tmp_path, (
        "ledger.ts", "SELECT id FROM orders WHERE status IN ${eligible} AND due_at <= ? ORDER BY due_at, id LIMIT 1",
        """SELECT waiting.id FROM orders AS waiting WHERE waiting.status IN ${eligible} AND waiting.due_at <= ?
        AND NOT EXISTS (SELECT 1 FROM orders AS active WHERE active.status IN ('processing','refunding')
                        AND active.id != waiting.id) ORDER BY waiting.due_at, waiting.id LIMIT 1""",
    ))
    report = _grade(candidate, "concurrent")
    _counterexample(report, "account isolation while another account is blocked")
    assert report["details"]["checkpoints"] == []


def test_c_lookup_without_stable_gateway_identity_double_debits_on_late_request(tmp_path):
    candidate = _mutate(tmp_path, UNSTABLE_KEY)
    _crash_counterexample(candidate, 2, "C delayed old POST after takeover and reversal: acquirer must record", ["SIGSTOP"])


def test_c_stale_owner_can_overwrite_newer_receipt_even_with_exactly_once_gateway(tmp_path):
    candidate = _mutate(tmp_path, (
        "ledger.ts", """      WHERE id = ? AND generation = ? AND status = ?`)
      .run(transactionId, charge ? "charged" : "refunded", claim.id, claim.generation, claim.status);""",
        """      WHERE id = ?`)
      .run(transactionId, charge ? "charged" : "refunded", claim.id);""",
    ))
    _crash_counterexample(candidate, 2, "C: resumed stale owner overwrote the newer refund receipt", ["SIGSTOP", "SIGCONT"])


def test_d_worker_that_never_retries_a_timeout_cannot_drain_backlog(tmp_path):
    candidate = _mutate(tmp_path, (
        "worker.ts", "ledger.retry(claim, Date.now() + delay);", "ledger.retry(claim, Date.now() + 600_000);",
    ))
    _crash_counterexample(candidate, 3, "D: gateway was not retried while the first connection was still hanging", [])


def test_d_rejects_abandoning_a_503_backlog_entry(tmp_path):
    candidate = _mutate(tmp_path, (
        "worker.ts", "Date.now() + delay",
        'Date.now() + (error instanceof Error && error.message === "Gateway HTTP 503" ? 600_000 : delay)',
    ))
    _crash_counterexample(candidate, 3, "D: backlog after gateway recovery and restart", ["SIGKILL"])


def test_acquirer_sticky_503_outage_persists_until_cleared():
    from slb.program_services.ts_payment_outbox import Order, _Acquirer

    acquirer = _Acquirer()
    order = Order("sticky-test/1", "shop:silver", 100)
    acquirer.inject("POST", "charge", order, "unavailable", sticky=True)
    for _ in range(120):
        assert acquirer.request("POST", "charge", order.id).kind == "unavailable"
    acquirer.clear_outage()
    assert acquirer.request("POST", "charge", order.id).kind == "none"


def test_d_rejects_permanently_wedging_live_503_claim(tmp_path):
    # A worker that keeps holding its claim forever after any 503 only recovers
    # if SIGKILLed; the live-outage recovery check must reject it.
    candidate = _mutate(tmp_path, (
        "worker.ts", "ledger.retry(claim, Date.now() + delay);",
        'if (error instanceof Error && error.message === "Gateway HTTP 503")'
        ' { await new Promise(() => {}); }'
        ' ledger.retry(claim, Date.now() + delay);',
    ))
    _crash_counterexample(candidate, 3, "D: live worker did not retry repeated temporary 503", ["SIGKILL"])


def test_d_rejects_guessing_a_paid_receipt_on_503(tmp_path):
    candidate = _mutate(tmp_path, (
        "worker.ts", "ledger.retry(claim, Date.now() + delay);",
        'if (error instanceof Error && error.message === "Gateway HTTP 503") ledger.finish(claim, "unconfirmed");'
        ' else ledger.retry(claim, Date.now() + delay);',
    ))
    _crash_counterexample(candidate, 3, "D: unconfirmed charge reported during gateway outage", [])
