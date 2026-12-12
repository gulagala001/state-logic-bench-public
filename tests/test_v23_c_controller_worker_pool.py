"""Offline Track C certification: controller/worker processes and a fenced HTTP sink."""

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.program_services.go_controller_worker_pool import Job, Pool
from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, _validate_report, summarize_reports
from slb.v2.track_c_program import ProgramServiceContext, ProgramServiceTaskBundle, grade_program_service_task

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/c23_go_controller_worker_lease_pool"
STARTER = TASK / "starter"
REFERENCE = TASK / "reference"
SPEC_NAME = "go_controller_worker_pool"
PROFILES = ("functional", "concurrent", "crash_recovery")
CHECKPOINTS = {
    "functional": ("queued_cancel_and_replay", "routed_results", "running_cancel"),
    "concurrent": ("independent_queues", "single_owner"),
    "crash_recovery": ("A_orphaned_execution", "B_committed_reply_lost", "C_frozen_owner", "D_restart_backlog"),
}
CRASH = CHECKPOINTS["crash_recovery"]
COVERAGE = {
    "functional": ["SAMPLED(3)"],
    "concurrent": ["CONCURRENT_SAMPLED(2,max_in_flight=5)"],
    "crash_recovery": ["CRASH_RECOVERY(4/4)"],
}
PUBLIC = {
    "task_format": "v2_cli_daemon",
    "track": "C",
    "task_id": TASK.name,
    "language": "go",
    "origin_date": "2026-11-27",
    "family": "controller_worker_lease_pool",
    "tier": 3,
    "quadrant": "distributed_physical_control",
    "required_profiles": list(PROFILES),
    "spec_file": "intent.md",
}
STARTER_FILES = {"go.mod", "main.go", "controller.go", "worker.go", "sink.go", "store.go", "http.go"}


def _slb(*args):
    script = Path(sys.executable).with_name("slb")
    run = subprocess.run([str(script), *map(str, args)], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, f"{run.args}\nstdout: {run.stdout}\nstderr: {run.stderr}"
    return json.loads(run.stdout)


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    out = tmp_path_factory.mktemp("controller-pool-public")
    metadata = _slb("export", "--task", TASK, "--track", "C", "--out", out)
    dest = out / TASK.name
    assert {p.name for p in out.iterdir()} == {TASK.name}
    assert metadata == {**PUBLIC, "export_dir": str(dest.resolve())}
    entries = {p.relative_to(dest).as_posix(): p for p in dest.rglob("*")}
    assert set(entries) == STARTER_FILES | {"intent.md", "task_public.json"}
    assert all(path.is_file() and not path.is_symlink() for path in entries.values())
    for name in STARTER_FILES:
        assert entries[name].read_bytes() == (STARTER / name).read_bytes()
    assert entries["intent.md"].read_bytes() == (TASK / "intent.md").read_bytes()
    assert json.loads(entries["task_public.json"].read_bytes()) == PUBLIC
    return dest


def test_metadata_registry_and_strict_public_export(exported):
    bundle = ProgramServiceTaskBundle.load(TASK)
    assert bundle.program_service_spec == SPEC_NAME and bundle.private_anchor is False
    assert bundle.public_metadata() == PUBLIC
    spec = get_program_service(bundle.program_service_spec)
    assert spec.crash_scenarios == CRASH and spec.max_in_flight == 5
    assert 20 <= len((exported / "intent.md").read_text().splitlines()) <= 28
    module, _, directive, version = (exported / "go.mod").read_text().split()
    assert (module, directive, version) == ("module", "go", "1.26")
    public_text = "\n".join(p.read_text() for p in exported.iterdir())
    assert not any(name in public_text for name in (*CRASH, "program_service_spec", "max_wall_seconds", f"{SPEC_NAME}.py"))


def test_exported_starter_completes_a_normal_job(exported, tmp_path):
    ctx = ProgramServiceContext(
        candidate_dir=exported, workdir=tmp_path, language="go", deadline=time.monotonic() + 50,
    )
    job = Job("normal-job", "qa", "render", "Résumé: 你好", 20)
    try:
        with Pool(ctx, "starter-happy-path") as pool:
            queued = pool.submit(job)
            assert queued["status"] == "queued"
            assert (queued["id"], queued["tenant"], queued["queue"], queued["payload"], queued["work_ms"]) == (
                job.id, job.tenant, job.queue, job.payload, job.work_ms,
            )
            pool.worker("happy-worker", job.queue)
            done = pool.status(job, "succeeded", "starter did not execute a normal job")
            pool.results([job], "starter happy path", workers={job.id: "happy-worker"})
            assert done["receipt"] and pool.submit(job) == done
    finally:
        ctx.cleanup()


def _assert_report(report, profile, verdict="PASS"):
    for key in ("task_id", "task_format", "track", "language", "family", "origin_date", "tier", "quadrant"):
        assert report[key] == PUBLIC[key], report
    assert report["official_eligible"] is False, report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert report["program_profile"] == profile, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        ("PASS", 1, "COMPLETED") if verdict == "PASS" else ("FAIL", 0, "COUNTEREXAMPLE_FOUND")
    ), report
    _validate_report(report, 1)


@pytest.fixture(scope="module")
def reference_reports(tmp_path_factory):
    out = tmp_path_factory.mktemp("controller-pool-reports")
    reports = {}
    for profile in PROFILES:
        target = out / f"{profile}.json"
        report = _slb(
            "grade", "--task", TASK, "--candidate", REFERENCE, "--profile", profile,
            "--out", target, "--fail-on-non-pass",
        )
        assert json.loads(target.read_bytes()) == report
        reports[profile] = report
    return reports


@pytest.mark.parametrize("profile", PROFILES)
def test_reference_passes_profile(reference_reports, profile):
    report = reference_reports[profile]
    _assert_report(report, profile)
    assert report["coverage"] == COVERAGE[profile], report
    assert report["details"]["checkpoints"] == list(CHECKPOINTS[profile]), report


def _counterexample(report, profile, diagnostic, checkpoints):
    _assert_report(report, profile, "FAIL")
    assert diagnostic in report["error"], report
    assert report["details"]["checkpoints"] == list(checkpoints), report
    assert report["coverage"] == ([f"CRASH_RECOVERY({len(checkpoints)}/4)"] if profile == "crash_recovery" else []), report


def _mutant(tmp_path, *changes):
    candidate = tmp_path / "candidate"
    shutil.copytree(REFERENCE, candidate)
    for name, before, after in changes:
        path = candidate / name
        src = path.read_text()
        assert src.count(before) == 1, (name, before)
        path.write_text(src.replace(before, after))
    return candidate


INTERRUPTIONS = {
    "A_orphaned_execution": [("doomed", "SIGKILL")],
    "B_committed_reply_lost": [("lost-reply", "SIGKILL")],
    "C_frozen_owner": [("frozen-A", "SIGSTOP"), ("frozen-A", "SIGCONT")],
    "D_restart_backlog": [("controller", "SIGKILL")],
}


def _assert_interruptions(report, scenarios):
    events = report["details"]["interruptions"]
    assert {
        scenario: [(event["process"], event["signal"]) for event in scenario_events]
        for scenario, scenario_events in events.items()
    } == {scenario: INTERRUPTIONS[scenario] for scenario in scenarios}, report


def test_reference_reached_real_crash_windows(reference_reports):
    _assert_interruptions(reference_reports["crash_recovery"], CRASH)


def _crash_counterexample(candidate, index, diagnostic):
    report = grade_program_service_task(TASK, candidate, profile="crash_recovery")
    _counterexample(report, "crash_recovery", diagnostic, CRASH[:index])
    _assert_interruptions(report, CRASH[:index + 1])


@pytest.fixture(scope="module")
def starter_report(exported):
    return grade_program_service_task(TASK, exported, profile="functional")


def test_starter_fails_running_cancel_at_the_external_commit_boundary(starter_report):
    _counterexample(
        starter_report, "functional", "409 Conflict job is already running",
        CHECKPOINTS["functional"][:2],
    )


def test_joint_score_requires_every_profile_and_vetoes_a_counterexample(reference_reports, starter_report, exported):
    reports = [reference_reports[profile] for profile in PROFILES]
    config = {"track_c_joint_profiles": DEFAULT_TRACK_C_JOINT_PROFILES}
    with pytest.raises(ValueError, match="missing required joint profile"):
        summarize_reports(reports[:-1], **config)
    summary = summarize_reports(reports, **config)["tracks"]["C"]
    assert summary["aggregation_mode"] == "joint_all_profiles"
    assert summary["required_profiles"] == list(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert set(summary["by_profile"]) == set(DEFAULT_TRACK_C_JOINT_PROFILES)
    full = summary["full_snapshot"]
    assert full["task_count"] == full["verdict_counts"]["PASS"] == 1
    assert full["micro_avg"] == full["family_macro_avg"] == 1.0
    with pytest.raises(ValueError, match="submission_sha256"):
        summarize_reports([starter_report, *reports[1:]], **config)
    starter = [starter_report, *(grade_program_service_task(TASK, exported, profile=p) for p in PROFILES[1:])]
    veto = summarize_reports(starter, **config)["tracks"]["C"]["full_snapshot"]
    assert veto["task_count"] == veto["verdict_counts"]["FAIL"] == 1
    assert veto["micro_avg"] == veto["family_macro_avg"] == 0.0


def test_concurrent_rejects_reserving_the_whole_pool_for_one_live_job(tmp_path):
    # Even though locks are short, one active job globally blocks every
    # other claim until its external result settles. Keep the POST pending
    # past the overlap probe so a transport timeout cannot free the slot.
    candidate = _mutant(tmp_path, (
        "controller.go",
        "var chosen savedJob",
        "for _, active := range c.jobs {\n"
        "\t\tif active.Status == running { return assignment{}, false, nil }\n"
        "\t}\n"
        "\tvar chosen savedJob",
    ), ("transport.go", "newRemote(base, 2*time.Second)", "newRemote(base, 20*time.Second)"))
    report = grade_program_service_task(TASK, candidate, profile="concurrent")
    _counterexample(report, "concurrent", "concurrent: distinct queues did not overlap at the Sink", ())


def test_a_rejects_expired_claims_that_never_become_eligible_again(tmp_path):
    # Lose the takeover transition, but leave normal queued claims intact.
    candidate = _mutant(tmp_path, (
        "model.go",
        "return !j.CancelPending && (j.Status == queued || (j.Status == running && j.LeaseUntil <= now))",
        "return !j.CancelPending && j.Status == queued",
    ))
    _crash_counterexample(candidate, 0, "A: orphaned running job did not complete after SIGKILL")


def test_b_rejects_a_takeover_that_writes_without_reconciling_the_prior_receipt(tmp_path):
    # The new epoch is a valid writer, but that alone does not imply the
    # previous epoch had no effect. Ignore the authoritative hit on takeover.
    candidate = _mutant(tmp_path, ("worker.go", "if found {", "if found && a.Epoch == 1 {"))
    _crash_counterexample(candidate, 1, "B after SIGKILL: Sink must record exactly one effect")


def test_c_rejects_resumed_writer_using_legacy_unfenced_posts(tmp_path):
    # Preserve controller ownership checks and reconciliation, but omit the
    # epoch at the one boundary that can reject an already-sent stale write.
    signature = "func (s sinkClient) commit(ctx context.Context, id string, result resultWrite) (resultRecord, error) {"
    candidate = _mutant(tmp_path, ("transport.go", signature, signature + "\n\tresult.Epoch = 0"))
    _crash_counterexample(candidate, 2, "C: resumed stale writer was accepted at the Sink")


def test_d_rejects_requeuing_canceled_jobs_during_restart(tmp_path):
    candidate = _mutant(tmp_path, (
        "store.go",
        "jobs[j.ID] = j",
        "if j.Status == canceled { j.Status = queued; j.Epoch = 0 }\n\t\tjobs[j.ID] = j",
    ))
    _crash_counterexample(candidate, 3, "D: controller restart resurrected a canceled job")
