"""Offline Track C certification against a real, independent webhook receiver."""

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.program_services.go_webhook_circuit_router import Event, _Session
from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, summarize_reports
from slb.v2.track_c_program import ProgramServiceContext, ProgramServiceTaskBundle, grade_program_service_task

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/c23_go_webhook_delivery_circuit_router"
STARTER = TASK / "starter"
REFERENCE = TASK / "reference"
SPEC = "go_webhook_circuit_router"
PROFILES = ("functional", "concurrent", "crash_recovery")
PUBLIC = {
    "task_format": "v2_cli_daemon",
    "track": "C",
    "task_id": TASK.name,
    "language": "go",
    "origin_date": "2026-11-27",
    "family": "webhook_delivery_circuit_router",
    "tier": 3,
    "quadrant": "business_collab_server",
    "required_profiles": list(PROFILES),
    "spec_file": "intent.md",
}

STARTER_FILES = {"go.mod", "main.go", "api.go", "model.go", "receiver.go", "store.go", "worker.go"}
MAX_IN_FLIGHT = 12
CHECKPOINTS = {
    "functional": ("scoped_delivery", "mode_and_terminal_states", "circuit_probe"),
    "concurrent": ("endpoint_isolation", "scoped_race"),
    "crash_recovery": ("A_committed_reply_lost", "B_durable_enqueue", "C_frozen_owner", "D_restart_backlog"),
}
COVERAGE = {
    "functional": "SAMPLED(3)",
    "concurrent": "CONCURRENT_SAMPLED(2,max_in_flight=12)",
    "crash_recovery": "CRASH_RECOVERY(4/4)",
}
DIAGNOSTICS = {
    "A": "unexpected physical repost of the committed event",
    "B": "durable queued event is missing after restart",
    "C": "resumed worker issued a stale POST",
    "D_mode": "disabled endpoint mode was not restored",
    "D_terminal": "terminal event was revived on restart",
    "concurrent": "healthy delivery was blocked by another endpoint",
}



def _slb(*args):
    cmd = [str(Path(sys.executable).with_name("slb")), *map(str, args)]
    run = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, f"{run.args}\nstdout: {run.stdout}\nstderr: {run.stderr}"
    return json.loads(run.stdout)


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    out = tmp_path_factory.mktemp("webhook-public")
    dest = out / TASK.name
    assert _slb("export", "--task", TASK, "--track", "C", "--out", out) == {
        **PUBLIC, "export_dir": str(dest.resolve()),
    }
    assert {p.name for p in out.iterdir()} == {TASK.name}
    return dest


def test_registry_and_export_are_public_only(exported):
    bundle = ProgramServiceTaskBundle.load(TASK)
    assert bundle.program_service_spec == SPEC and not bundle.private_anchor
    assert bundle.public_metadata() == PUBLIC
    spec = get_program_service(SPEC)
    assert spec.crash_scenarios == CHECKPOINTS["crash_recovery"]
    assert spec.max_in_flight == MAX_IN_FLIGHT
    entries = {p.relative_to(exported).as_posix(): p for p in exported.rglob("*")}
    assert set(entries) == STARTER_FILES | {"intent.md", "task_public.json"}
    assert all(p.is_file() and not p.is_symlink() for p in entries.values())
    for name in STARTER_FILES:
        assert entries[name].read_bytes() == (STARTER / name).read_bytes()
    assert entries["intent.md"].read_bytes() == (TASK / "intent.md").read_bytes()
    assert 20 <= len(entries["intent.md"].read_text().splitlines()) <= 28
    assert json.loads(entries["task_public.json"].read_bytes()) == PUBLIC
    mod = entries["go.mod"].read_text().split()
    assert mod[0] == "module" and mod[2:] == ["go", "1.26"]
    public_text = "\n".join(p.read_text() for p in entries.values())
    hidden = (*spec.crash_scenarios, "program_service_spec", "max_wall_seconds", f"{SPEC}.py")
    assert not any(token in public_text for token in hidden)


def _assert_report(report, profile, expected="PASS"):
    assert report["task_id"] == TASK.name and report["task_format"] == "v2_cli_daemon", report
    assert report["program_profile"] == profile, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert report["official_eligible"] is False, report
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        ("PASS", 1, "COMPLETED") if expected == "PASS" else ("FAIL", 0, "COUNTEREXAMPLE_FOUND")
    ), (report.get("error"), report["details"]["checkpoints"])


@pytest.fixture(scope="module")
def reference_reports():
    return {profile: grade_program_service_task(TASK, REFERENCE, profile=profile) for profile in PROFILES}


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("implementation", ["reference", "lookup-first"])
def test_reference_passes_profile(reference_reports, profile, implementation, tmp_path):
    if implementation == "lookup-first":
        candidate = _mutate(tmp_path, (
            "worker.go", "if a.wasUncertain {", "if a.allowSend || a.wasUncertain {",
        ))
        report = grade_program_service_task(TASK, candidate, profile=profile)
    else:
        report = reference_reports[profile]
    _assert_report(report, profile)
    assert report["coverage"] == [COVERAGE[profile]], report
    assert report["details"]["checkpoints"] == list(CHECKPOINTS[profile]), report
    if implementation == "lookup-first" and profile == "crash_recovery":
        receiver = report["details"]["audit"]["A_committed_reply_lost"]["receiver"]
        post, = receiver["post_attempts"]
        assert any(row["status"] == 404 and row["at"] < post["arrived"] for row in receiver["receipt_gets"])


@pytest.fixture(scope="module")
def starter_report(exported):
    return grade_program_service_task(TASK, exported, profile="functional")


def _counterexample(report, profile, diagnostic, checkpoints):
    _assert_report(report, profile, "FAIL")
    assert diagnostic in report["error"], report
    assert report["details"]["checkpoints"] == list(checkpoints), report
    coverage = [f"CRASH_RECOVERY({len(checkpoints)}/4)"] if profile == "crash_recovery" else []
    assert report["coverage"] == coverage, report


def test_joint_score_requires_all_profiles_and_vetoes_a_counterexample(reference_reports, starter_report, exported):
    reports = [reference_reports[p] for p in PROFILES]
    for profile, report in zip(PROFILES, reports, strict=True):
        _assert_report(report, profile)
    config = {"track_c_joint_profiles": DEFAULT_TRACK_C_JOINT_PROFILES}
    with pytest.raises(ValueError, match="missing required joint profile"):
        summarize_reports(reports[:-1], **config)
    joint = summarize_reports(reports, **config)["tracks"]["C"]
    assert joint["aggregation_mode"] == "joint_all_profiles"
    assert set(joint["by_profile"]) == set(DEFAULT_TRACK_C_JOINT_PROFILES)
    full = joint["full_snapshot"]
    assert full["task_count"] == full["verdict_counts"]["PASS"] == 1
    assert full["micro_avg"] == full["family_macro_avg"] == 1.0
    with pytest.raises(ValueError, match="submission_sha256"):
        summarize_reports([starter_report, *reports[1:]], **config)
    starter = [starter_report, *(grade_program_service_task(TASK, exported, profile=p) for p in PROFILES[1:])]
    veto = summarize_reports(starter, **config)["tracks"]["C"]["full_snapshot"]
    assert veto["task_count"] == veto["verdict_counts"]["FAIL"] == 1
    assert veto["micro_avg"] == veto["family_macro_avg"] == 0.0


def _mutate(path, *changes):
    candidate = path / "candidate"
    shutil.copytree(REFERENCE, candidate)
    for name, original, replacement in changes:
        source = candidate / name
        text = source.read_text()
        assert text.count(original) == 1, (name, original)
        source.write_text(text.replace(original, replacement))
    return candidate


def _crash_counterexample(candidate, index, diagnostic):
    report = grade_program_service_task(TASK, candidate, profile="crash_recovery")
    _counterexample(report, "crash_recovery", diagnostic, CHECKPOINTS["crash_recovery"][:index])
    return report


def test_a_rejects_reposting_after_the_receiver_committed(tmp_path):
    # The receiver dedupes live retries, but an authoritative receipt makes
    # a second physical POST unnecessary, and the receiver audit detects it.
    candidate = _mutate(tmp_path, (
        "worker.go",
        "if receipt != nil {\n\t\t\treturn settle(ctx, s, a, receipt, false, false, false)\n\t\t}",
        "if receipt != nil {\n\t\t\tmissing = true\n\t\t}",
    ))
    _crash_counterexample(candidate, 0, DIAGNOSTICS["A"])


def test_a_rejects_treating_a_receipt_outage_as_absence(tmp_path):
    candidate = _mutate(tmp_path, (
        "receiver.go", "r.code == http.StatusNotFound",
        "r.code == http.StatusNotFound || r.code == http.StatusServiceUnavailable",
    ))
    report = _crash_counterexample(candidate, 0, DIAGNOSTICS["A"])
    receiver = report["details"]["audit"]["A_committed_reply_lost"]["receiver"]
    repost = receiver["post_attempts"][1]
    assert repost["worker"] == "new-worker"
    assert any(row["status"] == 503 and row["at"] < repost["arrived"] for row in receiver["receipt_gets"])


def test_c_rejects_resumed_worker_reissuing_a_retired_post(tmp_path):
    # A faulty retry refreshes its expired fence and resends after takeover.
    # The receiver dedupes this POST, so a ledger-only audit would miss it.
    candidate = _mutate(tmp_path, (
        "worker.go",
        "return nil // a stopped or retired worker cannot keep using this lease",
        "_, _ = postDelivery(ctx, client, target, a.event, worker, time.Now().Add(leaseDuration).UnixMilli())"
        "\n\t\treturn nil",
    ))
    _crash_counterexample(candidate, 2, DIAGNOSTICS["C"])


# Only the serve role's restart path is broken by these mutants. Worker
# startups still use the real store and the normal claim protocol.
_BEFORE_SERVE = "return runServer(ctx, addr, s)"


def _mutate_restart(path, change):
    return _mutate(path, ("main.go", _BEFORE_SERVE, f"""
        if err := s.update(ctx, func(st *state) (bool, error) {{
            changed := false
            for _, endpoints := range st.Endpoints {{
                for _, ep := range endpoints {{
                    {change}
                }}
            }}
            return changed, nil
        }}); err != nil {{ return err }}
        {_BEFORE_SERVE}"""))


def test_b_rejects_losing_acked_unsent_events_on_boot(tmp_path):
    candidate = _mutate_restart(tmp_path, """
        for id, event := range ep.Events {
            if event.Status == queued { delete(ep.Events, id); changed = true }
        }
    """)
    _crash_counterexample(candidate, 1, DIAGNOSTICS["B"])


def test_d_rejects_posting_new_work_while_circuit_is_open_before_restart(tmp_path):
    # Buggy scheduler: keeps admitting fresh queued work while the circuit is
    # open before SIGKILL instead of holding new events for the cooldown.
    candidate = _mutate(tmp_path, (
        "worker.go",
        "live := ep.Mode == active && (ep.Circuit != open || ep.OpenUntil <= now)",
        """live := ep.Mode == active && (ep.Circuit != open || ep.OpenUntil <= now)
	if ep.Mode == active && ep.Circuit == open {
		var leak *storedEvent
		for _, e := range ep.Events {
			if !e.terminal() && !e.CancelRequested && e.PendingUntil == 0 && e.RetryAt <= now {
				if leak == nil || e.Order > leak.Order {
					leak = e
				}
			}
		}
		if leak != nil {
			return leak, true
		}
	}""",
    ))
    _crash_counterexample(candidate, 3, "physical POST bypassed open circuit before restart")


def test_d_rejects_expiring_open_cooldown_on_boot(tmp_path):
    # Restore the open flag, but treat persisted deadlines as elapsed. Keep
    # the nonzero send intent so this worker still reconciles before retrying.
    candidate = _mutate_restart(tmp_path, """
        if ep.Circuit == open {
            ep.OpenUntil = 0
            for _, event := range ep.Events {
                if event.PendingUntil != 0 { event.PendingUntil = 1 }
            }
            changed = true
        }
    """)
    report = _crash_counterexample(candidate, 3, "D_restart_backlog:")
    # Depending on the poll boundary, the verifier observes the premature
    # half-open transition or the physical POST it authorized.
    assert report["error"].endswith(("physical POST bypassed open circuit cooldown",
                                     "circuit did not remain open during its quiet window",
                                     "physical POST bypassed the persisted open cooldown after restart")), report


def test_d_rejects_reviving_disabled_destinations_on_boot(tmp_path):
    candidate = _mutate_restart(tmp_path, """
        if ep.Mode == disabled { ep.Mode = active; changed = true }
    """)
    _crash_counterexample(candidate, 3, DIAGNOSTICS["D_mode"])


def test_d_rejects_requeuing_terminal_events_on_boot(tmp_path):
    candidate = _mutate_restart(tmp_path, """
        for _, event := range ep.Events {
            if event.Status == dead || event.Status == canceled {
                event.Status = queued; changed = true
            }
        }
    """)
    _crash_counterexample(candidate, 3, DIAGNOSTICS["D_terminal"])


def test_concurrent_rejects_globally_serializing_live_destinations(tmp_path):
    # This scheduler refuses all claims while any delivery is in flight.
    # Give the stuck request time to overlap the entire healthy burst, so
    # this case cannot pass by clearing its global slot just before the probe.
    candidate = _mutate(
        tmp_path,
        ("worker.go", "e, send := ep.next(now)", """
        for _, endpoints := range st.Endpoints {
            for _, other := range endpoints {
                if other != ep && other.Claim != nil && other.Claim.Until > now { return false, nil }
            }
        }
        e, send := ep.next(now)"""),
        ("worker.go", "1500 * time.Millisecond", "4 * time.Second"),
        ("receiver.go", "550 * time.Millisecond", "3 * time.Second"),
    )
    report = grade_program_service_task(TASK, candidate, profile="concurrent")
    _counterexample(report, "concurrent", DIAGNOSTICS["concurrent"], ())


def test_exported_starter_can_deliver_one_normal_webhook(exported, tmp_path):
    ctx = ProgramServiceContext(candidate_dir=exported, workdir=tmp_path, language="go",
                                deadline=time.monotonic() + 40)
    event = Event("ordinary-tenant", "invoices", "invoice-0001", "Receipt for 商品 42")
    try:
        with _Session(ctx, "starter-smoke") as session:
            session.put(event.scope, session.receiver.base("customer/incoming"))
            assert session.enqueue(event)["status"] == "queued"
            session.worker("normal-worker")
            session.delivered(event, worker="normal-worker")
            session.counts(event, 1, "starter did not send exactly one ordinary webhook")
            session.ledger((event,))
    finally:
        ctx.cleanup()


def test_starter_fails_destination_circuit_breaking(starter_report):
    _counterexample(starter_report, "functional", "breaker did not open after repeated receiver failures",
                    CHECKPOINTS["functional"][:2])


def test_reference_reached_all_real_crash_boundaries(reference_reports):
    report = reference_reports["crash_recovery"]
    _assert_report(report, "crash_recovery")
    audit = report["details"]["audit"]
    a, b, c, d = (audit[key] for key in CHECKPOINTS["crash_recovery"])

    def signaled(scenario):
        return [(row["role"], row["signal"]) for row in scenario["signals"]]

    assert signaled(a) == [("old-worker", "SIGKILL"), ("serve", "SIGKILL")]
    assert len(a["receiver"]["post_attempts"]) == 1
    assert a["receiver"]["post_attempts"][0]["outcome"] == "reply_dropped"
    assert a["observations"]["committed_before_kill"]["at"] <= a["signals"][0]["at"]
    assert any(row["status"] == 200 and row["at"] > a["observations"]["restarted_at"]
               for row in a["receiver"]["receipt_gets"])

    assert signaled(b) == [("serve", "SIGKILL")]
    assert b["observations"]["pre_crash_post_count"] == 0
    queued = {tuple(key) for key in b["observations"]["restarted_queued"]}
    assert len(queued) == 3
    assert queued == {tuple(row["key"]) for row in b["receiver"]["effects"]}
    assert all(row["arrived"] > b["signals"][0]["at"] for row in b["receiver"]["post_attempts"])

    assert signaled(c) == [("worker-A", "SIGSTOP"), ("worker-B", "SIGKILL"), ("worker-A", "SIGCONT")]
    stopped, killed_b, resumed = c["signals"]
    assert stopped["pid"] == resumed["pid"] == c["observations"]["stop_confirmed"]["pid"]
    assert stopped["pid"] != killed_b["pid"] == c["observations"]["b_pid"]
    old_request = c["observations"]["old_gate_result"]
    assert (old_request["worker"], old_request["status"], old_request["outcome"]) == ("worker-A", 409, "lease_expired")
    effect, wake = c["receiver"]["effects"]
    assert effect["worker"] == "worker-B" and wake["worker"] == "worker-A"
    assert c["observations"]["stop_confirmed"]["at"] <= effect["at"] < resumed["at"] < wake["at"]
    assert c["observations"]["a_stopped_during_commit"] is True
    assert len(c["receiver"]["post_attempts"]) == 3  # old attempt, takeover, wake witness

    assert signaled(d) == [("pre-crash-A", "SIGKILL"), ("pre-crash-B", "SIGKILL"), ("serve", "SIGKILL")]
    assert d["observations"]["open_before_kill"]["at"] <= d["signals"][0]["at"]
    assert d["observations"]["circuit_after_restart"] == "open"
    assert len(d["receiver"]["effects"]) == 5  # three pre-open backlog, one post-open backlog, and the re-enabled survivor
