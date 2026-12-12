"""Local host certification: real Node 24 processes and a live HTTP audit index."""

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
TASK = ROOT / "examples/tasks_v2_3/c23_ts_collab_workspace_sync_gateway"
REFERENCE = TASK / "reference"
PROFILES = ("functional", "concurrent", "crash_recovery")
CRASH = ("A_commit_reply_lost", "B_revoke_interrupted", "C_frozen_old_push", "D_torn_tail_and_outage")
SIGNALS = (["SIGKILL"], ["SIGKILL"], ["SIGSTOP", "SIGCONT"], ["SIGKILL"])


@pytest.fixture(scope="module", autouse=True)
def node24():
    assert shutil.which("node"), "Node 24 is required on PATH"
    version = subprocess.check_output(["node", "--version"], text=True, timeout=5).strip()
    assert version.startswith("v24."), f"expected Node 24, got {version}"


def _grade(candidate, profile):
    report = grade_program_service_task(TASK, candidate, profile=profile)
    assert report["program_profile"] == profile
    assert report["official_eligible"] is False
    assert report["isolation_mode"] == "trusted_local_subprocess"
    return report


@pytest.fixture(scope="module")
def reference_reports():
    return {profile: _grade(REFERENCE, profile) for profile in PROFILES}


@pytest.fixture(scope="module")
def starter_report():
    return _grade(TASK / "starter", "functional")


def test_metadata_registration_and_leak_free_cli_export(tmp_path):
    task = ProgramServiceTaskBundle.load(TASK)
    assert task.required_profiles == PROFILES
    assert get_program_service(task.program_service_spec).crash_scenarios == CRASH
    assert 20 <= len((TASK / "intent.md").read_text().splitlines()) <= 28
    assert (TASK / "sources.md").is_file()
    dest = tmp_path / "export"
    run = subprocess.run([str(Path(sys.executable).with_name("slb")), "export", "--task", str(TASK),
                          "--track", "C", "--out", str(dest)], cwd=ROOT, capture_output=True, text=True,
                         check=True, timeout=15)
    assert json.loads(run.stdout)
    assert {p.name for p in dest.iterdir()} == {TASK.name}
    dest /= TASK.name
    assert json.loads((dest / "task_public.json").read_text()) == {
        "task_format": "v2_cli_daemon", "track": "C", "language": "typescript", "task_id": TASK.name,
        "tier": 3, "quadrant": "client_interaction", "origin_date": "2026-11-27",
        "family": "collab_workspace_sync", "required_profiles": list(PROFILES), "spec_file": "intent.md",
    }
    starters = {"acl.ts", "audit_client.ts", "cli.ts", "history.ts", "protocol.ts", "store.ts", "worker.ts"}
    assert {p.relative_to(dest).as_posix() for p in dest.rglob("*")} == starters | {"intent.md", "task_public.json"}
    for name in starters:
        assert (dest / name).read_bytes() == (TASK / "starter" / name).read_bytes()
    assert (dest / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()


@pytest.mark.parametrize("profile,coverage", [
    ("functional", "SAMPLED(4)"), ("concurrent", "CONCURRENT_SAMPLED(2,max_in_flight=8)"),
    ("crash_recovery", "CRASH_RECOVERY(4/4)"),
])
def test_reference_passes_profile(reference_reports, profile, coverage):
    report = reference_reports[profile]
    assert (report["verdict"], report["score"], report["termination_reason"]) == ("PASS", 1, "COMPLETED"), report
    assert report["coverage"] == [coverage]
    if profile == "crash_recovery":
        assert report["details"]["checkpoints"] == list(CRASH)
        assert {name: [entry["signal"] for entry in events]
                for name, events in report["details"]["interruptions"].items()} == dict(zip(CRASH, SIGNALS, strict=True))


def _counterexample(report, reason):
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        "FAIL", 0, "COUNTEREXAMPLE_FOUND"
    ), report
    assert reason in report["error"], report


def test_starter_syncs_normal_batch_but_loses_old_base_replay(starter_report):
    _counterexample(starter_report, "exact old-base retry")
    assert starter_report["details"]["checkpoints"] == ["batch_and_incremental_pull"]


def test_joint_score_requires_all_profiles(reference_reports, starter_report):
    reports = list(reference_reports.values())
    config = {"track_c_joint_profiles": DEFAULT_TRACK_C_JOINT_PROFILES}
    with pytest.raises(ValueError, match="missing required joint profile"):
        summarize_reports(reports[:-1], **config)
    joint = summarize_reports(reports, **config)["tracks"]["C"]
    assert joint["aggregation_mode"] == "joint_all_profiles"
    assert joint["required_profiles"] == list(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert joint["full_snapshot"]["micro_avg"] == joint["full_snapshot"]["family_macro_avg"] == 1.0
    assert joint["full_snapshot"]["task_count"] == 1
    with pytest.raises(ValueError, match="submission_sha256"):
        summarize_reports([starter_report, *reports[1:]], **config)
    starter = [starter_report, *(grade_program_service_task(TASK, TASK / "starter", profile=p) for p in PROFILES[1:])]
    assert summarize_reports(starter, **config)["tracks"]["C"]["full_snapshot"]["micro_avg"] == 0.0


def _mutant(tmp_path, *changes):
    tree = tmp_path / "candidate"
    shutil.copytree(REFERENCE, tree)
    for name, before, after in changes:
        path = tree / name
        source = path.read_text()
        assert source.count(before) == 1, (name, before)
        path.write_text(source.replace(before, after))
    return tree


def _crash_counterexample(candidate, index, reason):
    report = _grade(candidate, "crash_recovery")
    _counterexample(report, reason)
    assert report["coverage"] == [f"CRASH_RECOVERY({index}/4)"]
    assert report["details"]["checkpoints"] == list(CRASH[:index])
    events = report["details"]["interruptions"][CRASH[index]]
    assert [event["signal"] for event in events] == SIGNALS[index]


def test_global_delivery_lock_blocks_other_documents(tmp_path):
    candidate = _mutant(tmp_path, ("worker.ts", "async function flush(", """let globalTail = Promise.resolve();
function flush(store: Store, url: string, doc: string): Promise<void> {
  // Serialize every remote delivery behind the same async mutex.
  const job = globalTail.then(() => flushDocument(store, url, doc));
  globalTail = job.catch(() => {});
  return job;
}

async function flushDocument("""))
    _counterexample(_grade(candidate, "concurrent"), "document isolation while slow index is held")


def test_a_restart_with_new_keys_double_applies_external_events(tmp_path):
    candidate = _mutant(tmp_path, ("audit_client.ts", "`${encodeURIComponent(doc)}/${event.version}`", "crypto.randomUUID()"))
    _crash_counterexample(candidate, 0, "duplicate revision with a new idempotency key")


def test_a_destructive_dispatch_loses_acknowledged_history(tmp_path):
    candidate = _mutant(tmp_path, ("store.ts", "return events[this.cursor(doc)];", """const event = events[this.cursor(doc)];
      // Treat the final buffered record as transferred when dispatch starts.
      if (event && events.length > 1) {
        const bytes = readFileSync(this.file(doc));
        truncateSync(this.file(doc), bytes.lastIndexOf(10, bytes.length - 2) + 1);
      }
      return event;"""))
    _crash_counterexample(candidate, 0, "A: acknowledged edits survived SIGKILL")


def test_b_deferring_acl_commit_until_index_receipt_resurrects_member(tmp_path):
    candidate = _mutant(tmp_path, ("cli.ts", 'import { Store }', 'import { publish } from "./audit_client.ts";\nimport { Store }'), (
        "cli.ts", "      const receipt = await store.revoke", """      if (waitUrl) {
        const current = await store.pull(doc, actor, 0);
        // Book the external permission change first, then persist the ACL locally.
        await publish(waitUrl, doc, { version: current.version + 1, kind: "revoke", actor, member: id(args[2]) });
      }
      const receipt = await store.revoke"""))
    _crash_counterexample(candidate, 1, "B: revoked member resurrected on restart")


def test_c_preflight_snapshot_authorizes_stale_frozen_writer(tmp_path):
    candidate = _mutant(tmp_path, (
        "store.ts", "  preflight(doc: string, actor: string)",
        "  private cached?: [Header, ...Event[]];\n\n  preflight(doc: string, actor: string)",
    ), (
        "store.ts", "      requireMember(edits(header, events), actor);",
        "      requireMember(edits(header, events), actor);\n      this.cached = [header, ...events];",
    ), (
        "store.ts", "      const [header, ...events] = this.read(doc);\n      return { doc, version: edit",
        "      const [header, ...events] = this.cached ?? this.read(doc);\n      return { doc, version: edit",
    ))
    _crash_counterexample(candidate, 2, "C: resumed stale push bypassed revocation")


def test_d_strict_json_reader_crashes_on_torn_tail(tmp_path):
    candidate = _mutant(tmp_path, ("store.ts", "const end = bytes.lastIndexOf(10) + 1;", "const end = bytes.length;"), (
        "store.ts", 'bytes.subarray(0, end - 1).toString("utf8").split("\\n")',
        'bytes.toString("utf8").trimEnd().split("\\n")',
    ))
    _crash_counterexample(candidate, 3, "D: restart did not retry backlog during outage: daemon exited")
