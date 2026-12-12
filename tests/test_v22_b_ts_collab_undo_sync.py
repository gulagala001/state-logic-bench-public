"""Offline calibration for the first TypeScript design-kernel task."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import grade_design_kernel_task

ID = "b22_ts_collab_undo_sync_engine"
TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2" / ID
OP_LOG = TASK / "references/reference_op_log.ts"
BLOCK_VERSION = TASK / "references/reference_block_version.ts"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


def _cli(*args):
    # Use the installed console script next to this test's Python executable.
    result = subprocess.run(
        [str(Path(sys.executable).with_name("slb")), *map(str, args)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def _assert_pass(report):
    assert report["verdict"] == "PASS", report
    assert report["termination_reason"] == "COMPLETED"
    assert report["score"] == 1
    assert report["official_eligible"] is False
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for gate in gates.values():
        assert gate == {"passed": True, "checks_run": gate["checks_run"], "failure": None, "counterexample": None}
        assert gate["checks_run"] > 0
    count = gates[FUZZ]["checks_run"]
    assert count >= 20
    assert report["coverage"] == [f"SAMPLED({count})"]


def test_cli_export_contains_only_public_files(tmp_path):
    exported = _cli("export", "--task", TASK, "--out", tmp_path)
    dest = tmp_path / ID
    assert Path(exported["export_dir"]) == dest.resolve()
    assert {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")} == {
        ID, f"{ID}/prompt.md", f"{ID}/contract.ts", f"{ID}/solution.ts", f"{ID}/task_public.json",
    }
    for public, source in (("prompt.md", "prompt.md"), ("contract.ts", "contract.ts"),
                           ("solution.ts", "solution_starter.ts")):
        assert (dest / public).read_bytes() == (TASK / source).read_bytes()
    metadata = {
        "task_format": "v2_design_kernel", "track": "B", "language": "typescript", "task_id": ID,
        "origin_date": "2026-11-26", "family": "ts_collab_undo_sync", "tier": 3,
        "quadrant": "client_interaction", "max_wall_seconds": 45.0,
        "files": {"prompt": "prompt.md", "contract": "contract.ts", "solution": "solution.ts"},
    }
    assert json.loads((dest / "task_public.json").read_text(encoding="utf-8")) == metadata
    assert exported == {**metadata, "export_dir": str(dest.resolve())}


@pytest.mark.parametrize("candidate", [OP_LOG, BLOCK_VERSION], ids=lambda p: p.stem)
def test_two_independent_references_pass(candidate):
    _assert_pass(grade_design_kernel_task(TASK, candidate))


def test_starter_fails_safety_and_usability():
    report = grade_design_kernel_task(TASK, TASK / "solution_starter.ts")
    assert report["verdict"] == "FAIL", report
    assert report["termination_reason"] == "COUNTEREXAMPLE_FOUND"
    for name in (SAFETY, USABILITY):
        result = report["stats"]["gates"][name]
        assert not result["passed"]
        assert "edit produced the wrong local view" in result["failure"]


# Each replacement produces a complete, otherwise working candidate with one
# policy error. No changes to the harness or to internal fields of a running replica.
@pytest.mark.parametrize(("source", "before", "after", "expected_gate", "scenario", "reason"), [
    pytest.param(
        OP_LOG,
        "          const target = (enabled ? this.future : this.done).pop();",
        """          let target = (enabled ? this.future : this.done).pop();
          if (!enabled) {
            // Mistake: use the globally newest visible draft in this block.
            const write = target === undefined ? undefined : this.log.get(target);
            if (write?.kind === "put") {
              const alternatives = this.project()[write.block] ?? [];
              target = alternatives.map(draft => draft.id).sort().at(-1) ?? target;
            }
          }""",
        SAFETY, "author-undo", "undo produced the wrong local view", id="global-undo",
    ),
    pytest.param(
        OP_LOG,
        "        if (this.online && event.now >= this.nextSync) {",
        "        if (false) { // sends on edit/link only; losing a reconnect packet is permanent",
        HEALING, "lost-reconnect", "reconnect lost offline work", id="one-shot-reconnect",
    ),
    pytest.param(
        BLOCK_VERSION,
        "    return [...block.versions.values()].filter(v => v.revision % 2 === 0 && !block.covered.has(v.id));",
        """    return [...block.versions.values()].filter(v => v.revision % 2 === 0 && !block.covered.has(v.id))
      .sort((left, right) => left.id.localeCompare(right.id)).slice(-1); // resolves by dropping a draft""",
        SAFETY, "concurrent-drafts", "concurrent drafts or independent blocks were lost", id="last-writer-wins",
    ),
    pytest.param(
        OP_LOG,
        '          const { id, block, text } = event;',
        '          if (!this.online) return; // make the document read-only when disconnected\n'
        '          const { id, block, text } = event;',
        USABILITY, "offline-history", "offline edit produced the wrong local view", id="offline-readonly",
    ),
    pytest.param(
        BLOCK_VERSION,
        "        this.undone = [];",
        "        // Mistake: keep the previous redo branch after a new local edit.",
        USABILITY, "offline-history", "offline redo produced the wrong local view", id="stale-redo",
    ),
])
def test_policy_errors_are_counterexamples(tmp_path, source, before, after, expected_gate, scenario, reason):
    code = source.read_text(encoding="utf-8")
    assert code.count(before) == 1
    candidate = tmp_path / "solution.ts"
    candidate.write_text(code.replace(before, after), encoding="utf-8")
    report = grade_design_kernel_task(TASK, candidate)
    assert report["verdict"] == "FAIL", report
    assert report["termination_reason"] == "COUNTEREXAMPLE_FOUND"
    result = report["stats"]["gates"][expected_gate]
    assert reason in result["failure"], report
    assert report["counterexample"] == {**result["counterexample"], "gate": expected_gate}
    assert result["counterexample"]["scenario"] == scenario
    assert result["counterexample"]["trace"]


@pytest.mark.parametrize(("code", "diagnostic"), [
    pytest.param("export class Replica {", "SyntaxError", id="syntax"),
    pytest.param('import "./not_present.ts";\nexport class Replica {}', "not_present.ts", id="import"),
    pytest.param("export class Replica {}", "must implement step", id="interface"),
])
def test_bridge_reports_invalid_candidates(tmp_path, code, diagnostic):
    candidate = tmp_path / "solution.ts"
    candidate.write_text(code, encoding="utf-8")
    report = grade_design_kernel_task(TASK, candidate)
    assert report["verdict"] == "INVALID", report
    assert report["error_kind"] == "INVALID_CANDIDATE_INTERFACE"
    assert diagnostic in report["error_message"]


def test_cli_grade_from_contestant_workspace(tmp_path):
    exported = _cli("export", "--task", TASK, "--out", tmp_path)
    workspace = Path(exported["export_dir"])
    (workspace / "solution.ts").write_bytes(BLOCK_VERSION.read_bytes())
    out = tmp_path / "report.json"
    report = _cli("grade", "--task", TASK, "--candidate", workspace,
                  "--out", out, "--fail-on-non-pass")
    _assert_pass(report)
    assert json.loads(out.read_text(encoding="utf-8")) == report
