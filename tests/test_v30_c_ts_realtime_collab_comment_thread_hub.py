"""Local certification against real Node 24, SQLite, SSE and an HTTP notifier."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.v2.track_c_program import ProgramServiceTaskBundle, grade_program_service_task


ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v3_0/c30_ts_realtime_collab_comment_thread_hub"
PROFILES = ("functional", "concurrent", "crash_recovery")
CRASH = ("notifier_commit_reply_lost", "paused_with_offline_backlog")
SIGNALS = (["SIGKILL"], ["SIGSTOP", "SIGCONT", "SIGKILL"])


@pytest.fixture(scope="module", autouse=True)
def node24():
    assert shutil.which("node"), "Node 24 is required on PATH"
    version = subprocess.check_output(["node", "--version"], text=True, timeout=5).strip()
    assert version.startswith("v24."), f"expected Node 24, got {version}"


def _grade(candidate, profile, *, budget=None):
    report = grade_program_service_task(TASK, candidate, profile=profile, max_wall_seconds=budget)
    assert report["program_profile"] == profile
    assert report["official_eligible"] is False
    assert report["isolation_mode"] == "trusted_local_subprocess"
    return report


def _counterexample(report, reason):
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        "FAIL", 0, "COUNTEREXAMPLE_FOUND"
    ), report
    assert report["error_kind"] == "BEHAVIOR_FAILED"
    assert reason in report["error"], report
    assert "cleanup_errors" not in report["details"], report


def test_registration_and_leak_free_cli_export(tmp_path):
    bundle = ProgramServiceTaskBundle.load(TASK)
    assert bundle.required_profiles == PROFILES
    assert bundle.max_wall_seconds == 90.0
    assert get_program_service(bundle.program_service_spec).crash_scenarios == CRASH
    assert 18 <= len((TASK / "intent.md").read_text().splitlines()) <= 26
    dest = tmp_path / "export"
    subprocess.run([str(Path(sys.executable).with_name("slb")), "export", "--task", str(TASK),
                    "--track", "C", "--out", str(dest)], cwd=ROOT, capture_output=True, text=True,
                   check=True, timeout=15)
    assert {p.name for p in dest.iterdir()} == {TASK.name}
    dest /= TASK.name
    public = {
        "task_format": "v2_cli_daemon", "track": "C", "language": "typescript", "task_id": TASK.name,
        "tier": 3, "quadrant": "client_interaction", "origin_date": "2026-12-09",
        "family": "collab_comment_threads", "required_profiles": list(PROFILES), "spec_file": "intent.md",
    }
    assert json.loads((dest / "task_public.json").read_text()) == public
    starter = TASK / "starter"
    starters = {"src/cli.ts", "src/http.ts", "src/store.ts", "src/notifier.ts"}
    assert {p.relative_to(dest).as_posix() for p in dest.rglob("*")} == starters | {
        "src", "intent.md", "task_public.json",
    }
    for name in starters:
        assert (dest / name).read_bytes() == (starter / name).read_bytes()
    assert (dest / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()


@pytest.mark.parametrize("reference", ["reference_a", "reference_b"])
@pytest.mark.parametrize("profile,coverage", [
    ("functional", "SAMPLED(2)"),
    ("concurrent", "CONCURRENT_SAMPLED(2,max_in_flight=8)"),
    ("crash_recovery", "CRASH_RECOVERY(2/2)"),
])
def test_both_references_pass(reference, profile, coverage):
    report = _grade(TASK / reference, profile)
    assert (report["verdict"], report["score"], report["termination_reason"]) == ("PASS", 1, "COMPLETED"), report
    assert report["coverage"] == [coverage]
    if profile == "crash_recovery":
        assert report["details"]["checkpoints"] == list(CRASH)
        assert {name: [event["signal"] for event in events]
                for name, events in report["details"]["interruptions"].items()} == dict(zip(CRASH, SIGNALS, strict=True))


@pytest.mark.parametrize("profile,reason", [
    ("concurrent", "optimistic revision conflict"),
    ("crash_recovery", "restart did not reconcile committed and unsent mentions"),
])
def test_starter_fails_cleanly(profile, reason):
    # The starter loses a notification permanently. Exercise the budget-bound failure
    # without waiting through the full production profile budget.
    report = _grade(TASK / "starter", profile, budget=8.0)
    _counterexample(report, reason)
    if profile == "crash_recovery":
        assert report["details"]["interruptions"][CRASH[0]] == [{"signal": "SIGKILL"}]


def _mutant(tmp_path, file, original, replacement):
    tree = tmp_path / "candidate"
    shutil.copytree(TASK / "reference_a", tree)
    path = tree / "src" / file
    source = path.read_text()
    assert source.count(original) == 1
    path.write_text(source.replace(original, replacement))
    return tree


def test_resolve_reopen_without_compare_and_swap_is_rejected(tmp_path):
    candidate = _mutant(tmp_path, "store.ts", "AND revision=?`)", "AND ? >= 0`)")
    _counterexample(_grade(candidate, "concurrent"), "optimistic revision conflict")


def test_offline_replay_must_not_send_the_same_mention_again(tmp_path):
    candidate = _mutant(tmp_path, "store.ts", "          if (prior?.payload !== payload) throw",
                        """          if (prior?.payload === payload && op.kind === "reply" &&
              this.get(doc, op.thread_id).replies.some(reply => reply.reply_id === op.reply_id)) {
            this.#mention(doc, op.thread_id, op.body, op.reply_id, crypto.randomUUID());
          }
          if (prior?.payload !== payload) throw""")
    path = candidate / "src/store.ts"
    source = path.read_text()
    assert source.count("reply?: string)") == source.count("const key = JSON.stringify(") == 1
    path.write_text(source.replace("reply?: string)", "reply?: string, replayKey?: string)")
                    .replace("const key = JSON.stringify(", "const key = replayKey ?? JSON.stringify("))
    report = _grade(candidate, "functional")
    _counterexample(report, "offline replay: exactly one dispatch per mentioned comment: duplicate")
    assert report["details"]["checkpoints"] == ["anchored_review_and_live_updates"]


def test_lost_receipt_cannot_be_retried_with_a_new_dispatch_key(tmp_path):
    candidate = _mutant(tmp_path, "notifier.ts", "body: JSON.stringify(job)",
                        "body: JSON.stringify({ ...job, key: crypto.randomUUID() })")
    report = _grade(candidate, "crash_recovery")
    _counterexample(report, "restart did not reconcile committed and unsent mentions: duplicate")
    assert report["details"]["interruptions"][CRASH[0]] == [{"signal": "SIGKILL"}]


def test_serial_dispatcher_may_send_jules_first(tmp_path):
    candidate = _mutant(tmp_path, "store.ts", "for (const recipient of mentions(body))",
                        "for (const recipient of mentions(body).sort().reverse())")
    report = _grade(candidate, "crash_recovery", budget=10.0)
    assert report["verdict"] == "PASS", report
    assert report["details"]["checkpoints"] == list(CRASH)


def test_subscriber_backpressure_may_block_only_its_own_document(tmp_path):
    candidate = _mutant(tmp_path, "http.ts", "          const patch: Edit =", """          if (data.expected_rev === 10 && typeof data.body === "string" && data.body.length > 90_000) {
            const stalled = [...(listeners.get(doc) ?? [])][0];
            if (stalled) await new Promise<void>(resolve => stalled.res.once("close", resolve));
          }
          const patch: Edit =""")
    report = _grade(candidate, "concurrent")
    assert report["verdict"] == "PASS", report
    assert report["details"]["checkpoints"][-1] == "subscriber_and_notifier_isolation"


def test_pending_op_id_cannot_be_overwritten_before_the_gap_closes(tmp_path):
    candidate = _mutant(
        tmp_path, "store.ts",
        'if (prior?.payload !== payload) throw new Rejected("op_id reused for different work", 409);',
        '''if (prior?.payload !== payload) {
            this.db.prepare("UPDATE inbox SET payload=? WHERE doc=? AND op_id=? AND pending=1")
              .run(payload, doc, op.op_id);
          }''',
    )
    _counterexample(_grade(candidate, "functional"), "Replaced while queued")


def test_committed_op_id_cannot_be_reused_on_a_sibling_thread(tmp_path):
    candidate = _mutant(tmp_path, "store.ts", "PRIMARY KEY(doc, op_id)", "PRIMARY KEY(doc, thread, op_id)")
    path = candidate / "src/store.ts"
    source = path.read_text()
    for original, replacement in (
        ('SELECT payload FROM inbox WHERE doc=? AND op_id=?").get(doc, op.op_id)',
         'SELECT payload FROM inbox WHERE doc=? AND thread=? AND op_id=?").get(doc, op.thread_id, op.op_id)'),
        ('UPDATE inbox SET pending=0 WHERE doc=? AND op_id=?',
         'UPDATE inbox SET pending=0 WHERE doc=? AND thread=? AND op_id=?'),
        ('finish.run(doc, row.op_id)', 'finish.run(doc, thread, row.op_id)'),
    ):
        assert source.count(original) == 1
        source = source.replace(original, replacement)
    path.write_text(source)
    _counterexample(_grade(candidate, "functional"), "committed op_id was reused on a sibling thread")


def test_pending_op_id_cannot_be_reused_on_a_sibling_thread(tmp_path):
    candidate = _mutant(
        tmp_path, "store.ts", "const payload = JSON.stringify(op);",
        """const payload = JSON.stringify(op);
        this.db.prepare("DELETE FROM inbox WHERE doc=? AND op_id=? AND thread<>? AND pending=1")
          .run(doc, op.op_id, op.thread_id);""",
    )
    _counterexample(_grade(candidate, "functional"), "pending op_id was reused on a sibling thread")


def test_queued_offline_update_must_publish_a_complete_sse_snapshot(tmp_path):
    candidate = _mutant(tmp_path, "http.ts", "JSON.stringify(thread)",
                        'JSON.stringify(resource === "batch" ? { ...thread, anchor: undefined } : thread)')
    report = _grade(candidate, "functional")
    _counterexample(report, "GET or SSE snapshot missing anchor")
    assert report["details"]["checkpoints"] == ["anchored_review_and_live_updates"]


def test_slow_start_is_not_evidence_of_an_op_id_failure(tmp_path):
    candidate = _mutant(tmp_path, "cli.ts", "const store = new Store(",
                        "await new Promise(resolve => setTimeout(resolve, 4500));\nconst store = new Store(")
    result = _grade(candidate, "functional")
    assert result["verdict"] == "PASS", result
    assert len(result["details"]["checkpoints"]) == 2
    bundle = ProgramServiceTaskBundle.load(TASK)
    assert result["wall_seconds"] < bundle.max_wall_seconds
    assert [bundle.verifier_revision(p) for p in PROFILES] == [3, 2, 2]


def test_startup_failure_cannot_become_a_behavioral_counterexample(tmp_path):
    candidate = _mutant(tmp_path, "cli.ts", "const store = new Store(",
                        "process.exit(9);\nconst store = new Store(")
    result = _grade(candidate, "functional")
    assert result["verdict"] == "FAIL" and result["error_kind"] == "STARTUP_FAILED", result
    assert result["details"]["checkpoints"] == []
