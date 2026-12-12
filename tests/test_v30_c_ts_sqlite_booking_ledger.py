"""Host certification for both SQLite ledgers with live HTTP and process faults."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.v2.track_c_program import ProgramServiceTaskBundle, grade_program_service_task

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v3_0/c30_ts_sqlite_offline_booking_ledger"
PROFILES = ("functional", "concurrent", "crash_recovery")
CRASH = ("acquirer_commit_reply_lost", "paused_across_expiry", "durable_booking_on_restart")


@pytest.fixture(scope="module", autouse=True)
def node24_sqlite():
    assert shutil.which("node"), "Node 24 is required on PATH"
    output = subprocess.check_output(
        ["node", "-e", 'import("node:sqlite").then(({ DatabaseSync }) => '
         'console.log(process.version, typeof DatabaseSync))'], text=True, timeout=5,
    ).split()
    assert len(output) == 2 and output[0].startswith("v24.") and output[1] == "function", output


def test_clock_step_does_not_count_as_wrong_hold_deadline(monkeypatch):
    from slb.program_services import v3_ts_sqlite_booking_ledger as spec

    desk = object.__new__(spec._Desk)
    clock = iter([1_000, 850])
    monkeypatch.setattr(spec, "_now_ms", lambda: next(clock))
    monkeypatch.setattr(desk, "request", lambda *_: (201, {"holdId": "abc", "expiresAt": 1_500}))
    with pytest.raises(RuntimeError, match="wall clock moved backwards"):
        desk.attempt_hold("one", "customer", ttl=500)


def _grade(candidate, profile):
    report = grade_program_service_task(TASK, candidate, profile=profile)
    assert report["task_id"] == TASK.name and report["program_profile"] == profile
    assert report["official_eligible"] is False
    assert report["isolation_mode"] == "trusted_local_subprocess"
    return report


def _counterexample(report, *reasons):
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        "FAIL", 0, "COUNTEREXAMPLE_FOUND",
    ), report
    assert any(reason in report["error"] for reason in reasons), report


def test_metadata_registration_and_leak_free_cli_export(tmp_path):
    task = ProgramServiceTaskBundle.load(TASK)
    assert task.required_profiles == PROFILES and task.max_wall_seconds == 90.0
    assert get_program_service(task.program_service_spec).crash_scenarios == CRASH
    assert 18 <= len((TASK / "intent.md").read_text().splitlines()) <= 26
    out = tmp_path / "export"
    subprocess.run(
        [str(Path(sys.executable).with_name("slb")), "export", "--task", str(TASK),
         "--track", "C", "--out", str(out)],
        cwd=ROOT, capture_output=True, text=True, check=True, timeout=15,
    )
    assert {p.name for p in out.iterdir()} == {TASK.name}
    dest = out / TASK.name
    assert json.loads((dest / "task_public.json").read_text()) == {
        "task_format": "v2_cli_daemon", "task_id": TASK.name, "track": "C", "language": "typescript",
        "origin_date": "2026-12-09", "tier": 3, "quadrant": "business_collab_server",
        "family": "offline_booking_ledger", "required_profiles": list(PROFILES), "spec_file": "intent.md",
    }
    starter_files = {f"src/{name}.ts" for name in ("server", "db", "routes", "acquirer")}
    assert {p.relative_to(dest).as_posix() for p in dest.rglob("*")} == starter_files | {
        "src", "intent.md", "task_public.json",
    }
    for path in starter_files:
        assert (dest / path).read_bytes() == (TASK / "starter" / path).read_bytes()
    assert (dest / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()


@pytest.mark.parametrize("reference", ["reference_a", "reference_b"])
@pytest.mark.parametrize("profile,coverage", [
    ("functional", "SAMPLED(4)"),
    ("concurrent", "CONCURRENT_SAMPLED(5,max_in_flight=8)"),
    ("crash_recovery", "CRASH_RECOVERY(3/3)"),
])
def test_both_references_pass_each_profile(reference, profile, coverage):
    report = _grade(TASK / reference, profile)
    assert (report["verdict"], report["score"], report["termination_reason"]) == ("PASS", 1, "COMPLETED"), report
    assert report["coverage"] == [coverage]
    if profile == "crash_recovery":
        assert report["details"]["checkpoints"] == list(CRASH)
        events = report["details"]["interruptions"]
        assert {scenario: [entry["signal"] for entry in events[scenario]] for scenario in CRASH} == {
            CRASH[0]: ["SIGKILL"], CRASH[1]: ["SIGSTOP", "SIGCONT"], CRASH[2]: ["SIGKILL"],
        }


def test_starter_handles_the_happy_path():
    report = _grade(TASK / "starter", "functional")
    assert (report["verdict"], report["score"], report["termination_reason"]) == ("PASS", 1, "COMPLETED"), report


@pytest.mark.parametrize("profile,reasons", [
    ("concurrent", (
        "confirm/cancel race both charged and released the slot",
        "cancel raced a committed capture with no reply: released slot",
    )),
    ("crash_recovery", ("original booking after SIGKILL and a lost charge reply",)),
])
def test_starter_fails_cleanly(profile, reasons):
    _counterexample(_grade(TASK / "starter", profile), *reasons)


def _mutant(tmp_path, reference, *changes):
    tree = tmp_path / "candidate"
    shutil.copytree(TASK / reference, tree)
    for path, before, after in changes:
        source = tree / "src" / path
        text = source.read_text()
        assert text.count(before) == 1, (path, before)
        source.write_text(text.replace(before, after))
    return tree


def test_new_payment_identity_on_recovery_double_charges(tmp_path):
    tree = _mutant(tmp_path, "reference_a", (
        "payments.ts", "paymentId: intent.paymentId,",
        'paymentId: mode === "retry" ? crypto.randomUUID() : intent.paymentId,',
    ))
    report = _grade(tree, "crash_recovery")
    _counterexample(report, "exactly one external charge")
    assert report["coverage"] == ["CRASH_RECOVERY(0/3)"]
    assert report["details"]["interruptions"][CRASH[0]] == [{"signal": "SIGKILL"}]


def test_customer_scoped_availability_double_books_a_slot(tmp_path):
    tree = _mutant(tmp_path, "reference_b", (
        "journal.ts", "if (ownerId !== undefined) {",
        "if (ownerId !== undefined && this.requireHold(ownerId).customerId === customerId) {",
    ))
    _counterexample(_grade(tree, "concurrent"), "capacity-one contention")


def test_expiring_an_unresolved_capture_releases_paid_seat(tmp_path):
    tree = _mutant(tmp_path, "reference_b", (
        "journal.ts", 'if (owner.state.status !== "held" || owner.expiresAt > now) {',
        'if (owner.state.status === "confirmed" || owner.expiresAt > now) {',
    ))
    report = _grade(tree, "crash_recovery")
    _counterexample(report, "resuming past expiry with a committed capture and no reply: released slot")
    assert report["coverage"] == ["CRASH_RECOVERY(1/3)"]
    assert [entry["signal"] for entry in report["details"]["interruptions"][CRASH[1]]] == ["SIGSTOP", "SIGCONT"]


@pytest.mark.parametrize("report_error", [False, True])
def test_expired_hold_cannot_charge_after_reassignment(tmp_path, report_error):
    changes = [("routes.ts", 'if (hold.status !== "held" || hold.expiresAt <= Date.now())',
                'if (hold.status !== "held")')]
    reason = "expired hold accepted confirmation after reassignment"
    if report_error:
        # Even an error response must not hide a debit against the stale hold.
        capture = "const chargeId = await acquirer.capture(hold.holdId, amountCents);"
        changes.append((
            "routes.ts", capture, capture + "\n"
            '      if (hold.expiresAt <= Date.now()) return send(res, 409, { error: "Expired" });',
        ))
        reason = "confirming the reassigned hold produced an unexpected charge"
    tree = _mutant(tmp_path, "starter", *changes)
    _counterexample(_grade(tree, "functional"), reason)


def test_rejecting_an_expired_confirmation_cannot_release_its_successor(tmp_path):
    tree = _mutant(tmp_path, "reference_a", (
        "db.ts", 'if (hold.status !== "held") return { kind: "conflict" };',
        '''if (hold.status !== "held") {
        this.db.prepare("DELETE FROM holds WHERE slotId = ? AND status = 'held'").run(JSON.stringify(hold.slotId));
        return { kind: "conflict" };
      }''',
    ))
    _counterexample(_grade(tree, "functional"), "expired owner's confirmation disturbed the second buyer's hold")


def test_replaying_cancel_cannot_release_the_next_buyers_hold(tmp_path):
    tree = _mutant(tmp_path, "reference_a", (
        "db.ts", "SET status = 'cancelled' WHERE holdId = ? AND status = 'held'",
        "SET status = 'cancelled' WHERE slotId = (SELECT slotId FROM holds WHERE holdId = ?) AND status = 'held'",
    ))
    _counterexample(_grade(tree, "functional"), "replaying the old cancellation disturbed the successor")


def test_replaying_cancel_cannot_release_the_next_buyers_paid_seat(tmp_path):
    tree = _mutant(tmp_path, "reference_a", (
        "db.ts", "cancel(holdId: string): Hold | undefined {",
        """cancel(holdId: string): Hold | undefined {
    this.db.prepare(`DELETE FROM holds WHERE status='confirmed' AND slotId IN
      (SELECT slotId FROM holds WHERE holdId=? AND status='cancelled')`).run(holdId);""",
    ))
    _counterexample(_grade(tree, "functional"), "replaying the old cancellation disturbed the paid successor")


def test_cancelling_a_final_receipt_cannot_reopen_the_seat(tmp_path):
    tree = _mutant(tmp_path, "starter", (
        "db.ts", "WHERE holdId = ? AND status = 'held'", "WHERE holdId = ? AND status IN ('held', 'confirmed')",
    ))
    _counterexample(_grade(tree, "functional"), "cancelling a confirmed booking: released slot")


def test_a_fixed_acquirer_amount_does_not_match_every_checkout(tmp_path):
    tree = _mutant(tmp_path, "reference_a", (
        "payments.ts", "amountCents: intent.amountCents,", "amountCents: 2750,",
    ))
    _counterexample(_grade(tree, "functional"), "acquirer captured the wrong amount")


def test_second_granularity_expiry_is_rejected(tmp_path):
    tree = _mutant(tmp_path, "reference_a", (
        "db.ts", "const expiresAt = now + ttlMs;", "const expiresAt = now + Math.ceil(ttlMs / 1000) * 1000;",
    ))
    _counterexample(_grade(tree, "functional"), "does not match ttlMs")


def test_database_in_working_directory_does_not_survive_restart(tmp_path):
    tree = _mutant(tmp_path, "reference_a", (
        "db.ts", 'new DatabaseSync(join(dir, "bookings.sqlite"))', 'new DatabaseSync("bookings.sqlite")',
    ))
    report = _grade(tree, "crash_recovery")
    _counterexample(report, "original booking after SIGKILL and a lost charge reply")
    assert report["coverage"] == ["CRASH_RECOVERY(0/3)"]


def test_discarding_unpaid_holds_at_startup_releases_an_active_seat(tmp_path):
    schema_end = "CREATE INDEX IF NOT EXISTS pending_holds ON holds (holdId) WHERE status = 'pending';"
    tree = _mutant(tmp_path, "reference_a", (
        "db.ts", schema_end, schema_end + "\n      DELETE FROM holds WHERE status = 'held';",
    ))
    report = _grade(tree, "crash_recovery")
    _counterexample(report, "active unpaid hold after restart: released slot")
    assert report["coverage"] == ["CRASH_RECOVERY(2/3)"]
