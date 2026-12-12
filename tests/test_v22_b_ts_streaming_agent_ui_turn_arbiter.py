"""Offline calibration for the streaming agent UI design kernel."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import grade_design_kernel_task

ID = "b22_ts_streaming_agent_ui_turn_arbiter"
TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2" / ID
EPOCH = TASK / "references/reference_epoch_controller.ts"
JOURNAL = TASK / "references/reference_turn_journal.ts"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)
PUBLIC = {
    "task_format": "v2_design_kernel",
    "track": "B",
    "language": "typescript",
    "task_id": ID,
    "origin_date": "2026-11-26",
    "family": "ts_streaming_agent_ui_turn_arbiter",
    "tier": 3,
    "quadrant": "client_interaction",
    "max_wall_seconds": 45.0,
    "files": {"prompt": "prompt.md", "contract": "contract.ts", "solution": "solution.ts"},
}


def _cli(*args):
    # Use the installed console script from the same environment as pytest.
    result = subprocess.run(
        [str(Path(sys.executable).with_name("slb")), *map(str, args)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def _assert_local_report(report):
    assert report["task_id"] == ID, report
    # The direct/CLI grade paths use the local subprocess, not `slb run`.
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert report["official_eligible"] is False, report


def _assert_pass(report):
    _assert_local_report(report)
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "PASS", "COMPLETED", 1,
    ), report
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for gate in gates.values():
        assert gate["checks_run"] > 0
        assert gate == {
            "passed": True, "checks_run": gate["checks_run"], "failure": None, "counterexample": None,
        }
    count = gates[FUZZ]["checks_run"]
    assert count >= 20
    assert report["coverage"] == [f"SAMPLED({count})"]


def test_epoch_reference_passes_with_seeded_interleavings():
    seed = 7345
    report = grade_design_kernel_task(TASK, EPOCH, seed=seed)
    _assert_pass(report)
    assert report["stats"]["seed"] == seed


def test_cli_exact_public_export_and_grade_from_contestant_workspace(tmp_path):
    exported = _cli("export", "--task", TASK, "--out", tmp_path)
    workspace = tmp_path / ID
    assert exported == {**PUBLIC, "export_dir": str(workspace.resolve())}
    assert {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")} == {
        ID, f"{ID}/prompt.md", f"{ID}/contract.ts", f"{ID}/solution.ts", f"{ID}/task_public.json",
    }
    assert json.loads((workspace / "task_public.json").read_text(encoding="utf-8")) == PUBLIC
    for public, source in (
        ("prompt.md", "prompt.md"), ("contract.ts", "contract.ts"), ("solution.ts", "solution_starter.ts"),
    ):
        assert (workspace / public).read_bytes() == (TASK / source).read_bytes()

    (workspace / "solution.ts").write_bytes(JOURNAL.read_bytes())
    saved = tmp_path / "report.json"
    report = _cli("grade", "--task", TASK, "--candidate", workspace,
                  "--out", saved, "--fail-on-non-pass")
    _assert_pass(report)
    assert json.loads(saved.read_text(encoding="utf-8")) == report


def _assert_failure(report):
    _assert_local_report(report)
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0,
    ), report
    assert report["error_kind"] == "GATE_FAILED", report


def _assert_counterexample(report, gate, scenario, reason, channel):
    result = report["stats"]["gates"][gate]
    assert result["passed"] is False, report
    assert reason in (result["failure"] or ""), report
    counterexample = result["counterexample"]
    assert counterexample["scenario"] == scenario, report
    assert counterexample["trace"], report
    assert set(counterexample["expected"]) == set(counterexample["observed"]) == {channel}, report
    assert counterexample["observed"][channel] != counterexample["expected"][channel], report
    return result


def test_starter_fails_safety_and_usability():
    report = grade_design_kernel_task(TASK, TASK / "solution_starter.ts")
    _assert_failure(report)
    for gate, scenario in ((SAFETY, "approval-fences"), (USABILITY, "live-input")):
        result = _assert_counterexample(report, gate, scenario, "submitted message did not open a stream", "calls")
        assert result["counterexample"]["observed"]["calls"] == [], report


# Keep the candidate executable and change one behavior at a time. The grader
# still observes only public events, world calls and snapshots.
@pytest.mark.parametrize(("before", "after", "gate", "scenario", "reason", "channel"), [
    pytest.param(
        "if (epoch && epoch.input.turn === event.turn) this.applyFrame(epoch, event.seq, event.frame);",
        "if (epoch) this.applyFrame(epoch, event.seq, event.frame);",
        SAFETY, "retired-callbacks", "retired frame changed the transcript", "view", id="retired-frame",
    ),
    pytest.param(
        'epoch.input.turn === event.turn && epoch.outstanding.get(event.tool)?.phase === "running"',
        'epoch.outstanding.get(event.tool)?.phase === "running"',
        SAFETY, "retired-callbacks", "retired tool result changed the transcript", "view", id="retired-result",
    ),
    pytest.param(
        "if (!tool.approval) this.launch(epoch, work);",
        "this.launch(epoch, work);",
        SAFETY, "approval-fences", "unapproved tool executed", "calls", id="run-before-approval",
    ),
    pytest.param(
        "else epoch.outstanding.delete(event.tool);",
        "else this.launch(epoch, work);",
        SAFETY, "approval-fences", "denied tool executed", "calls", id="run-after-denial",
    ),
    pytest.param(
        "if (resume && epoch && !epoch.done) {",
        'if (resume && epoch && !epoch.done && ![...epoch.outstanding.values()]'
        '.some(work => work.phase === "approval")) {',
        HEALING, "resume-with-approval", "reconnect did not resume from the contiguous cursor", "calls",
        id="block-resume-on-approval",
    ),
    pytest.param(
        "if (this.now >= work.deadline) {",
        'if (work.phase === "approval" && this.now >= work.deadline) {',
        HEALING, "silent-work", "silent tool did not release the queued turn", "calls", id="no-tool-deadline",
    ),
    pytest.param(
        "} else this.waiting.push(input);",
        "} else if (!epoch) this.waiting.push(input);",
        USABILITY, "live-input", "queued input not visible during streaming", "view", id="reject-input-while-busy",
    ),
    pytest.param(
        'if (event.mode === "interrupt") {',
        'if (event.mode === "interrupt" && (!epoch || this.waiting.length === 0)) {',
        USABILITY, "live-input", "correction did not preempt streaming", "calls", id="queue-correction-behind-backlog",
    ),
])
def test_policy_errors_are_counterexamples(tmp_path, before, after, gate, scenario, reason, channel):
    source = EPOCH.read_text(encoding="utf-8")
    assert source.count(before) == 1, before
    candidate = tmp_path / "solution.ts"
    candidate.write_text(source.replace(before, after), encoding="utf-8")

    report = grade_design_kernel_task(TASK, candidate)
    _assert_failure(report)
    result = _assert_counterexample(report, gate, scenario, reason, channel)
    assert report["counterexample"] == {**result["counterexample"], "gate": gate}, report
    assert report["error_message"] == result["failure"], report
