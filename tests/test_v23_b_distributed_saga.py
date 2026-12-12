"""Offline qualification of the Saga task, including targeted mechanism regressions."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/b23_go_distributed_saga_compensation_coordinator"
REFERENCES = ("reference_imperative.go", "reference_projection.go")
SAFETY, USABILITY, HEALING, FUZZ = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)
GATES = (SAFETY, USABILITY, HEALING, FUZZ)


def cli(*args: str | Path) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "slb.cli", *map(str, args)], cwd=ROOT,
        text=True, capture_output=True, timeout=105, check=False,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


def grade(path: Path) -> dict:
    return cli("grade", "--task", TASK, "--track", "B", "--candidate", path)


@pytest.mark.parametrize("reference", REFERENCES)
def test_reference_grades_locally(reference: str) -> None:
    report = grade(TASK / "references" / reference)
    assert report["verdict"] == "PASS", report
    assert report["score"] == 1
    assert report["termination_reason"] == "COMPLETED"
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    assert all(result["passed"] for result in gates.values())
    assert gates[FUZZ]["checks_run"] >= 20
    assert f'SAMPLED({gates[FUZZ]["checks_run"]})' in report["coverage"]


def test_export_is_only_the_public_port(tmp_path: Path) -> None:
    cli("export", "--task", TASK, "--track", "B", "--out", tmp_path)
    export = tmp_path / TASK.name
    copies = {"prompt.md": "prompt.md", "contract.go": "contract.go",
              "go.mod": "go.mod", "solution.go": "solution_starter.go"}
    assert {p.name for p in export.iterdir()} == {*copies, "task_public.json"}
    for public, source in copies.items():
        assert (export / public).read_bytes() == (TASK / source).read_bytes()
    public = json.loads((export / "task_public.json").read_text())
    assert public["files"] == {
        "prompt": "prompt.md", "contract": "contract.go", "solution": "solution.go",
    }
    assert public["language"] == "go"
    assert public["tier"] == 3
    assert public["quadrant"] == "business_collab_server"
    assert public["origin_date"] == "2026-11-27"
    assert set(public) == {
        "task_format", "track", "task_id", "origin_date", "family", "tier", "quadrant",
        "max_wall_seconds", "language", "files",
    }
    lines = (export / "prompt.md").read_text().splitlines()
    assert 10 <= len(lines) <= 14 and all(lines)


# Each candidate is an otherwise-good implementation with one changed decision.
# Only test construction knows these Go symbols; the grader sees public effects.
@pytest.mark.parametrize("old,new,gate,scenario,code", [
    pytest.param(
        "return w.reversible[len(w.reversible)-1]", "return w.reversible[0]",
        SAFETY, "cancel-late-success", "reverse_order", id="unwinds-oldest-first",
    ),
    pytest.param(
        'if w.attempt.ticket == "" || e.Ticket != w.attempt.ticket {',
        'if w.attempt.ticket == "" {',
        SAFETY, "cancel-late-success", "unsettled_attempt", id="stale-forward-receipt-settles-live-ticket",
    ),
    pytest.param(
        "&& w.cancelRequested && !w.committed {", "&& false {",
        SAFETY, "cancel-late-success", "canceled_dispatch", id="dispatches-next-after-cancel",
    ),
    pytest.param(
        "if w.steps[index].Pivot {", "if false {",
        SAFETY, "pending-pivot-landed", "undo_after_pivot", id="rolls-back-landed-pivot",
    ),
    pytest.param(
        "if exists || len(e.Steps) == 0 {", "if exists || len(e.Steps) == 0 || c.active.Len() != 0 {",
        USABILITY, "parallel-through-review", "independent_booking_stalled", id="serializes-independent-bookings",
    ),
    pytest.param(
        "w.phase = forwardDelay\n\t\tw.retryAt = t.coordinator.now + sagaRetryDelay",
        "w.phase = forwardDelay\n\t\tw.retryAt = t.coordinator.now + 1_000_000",
        USABILITY, "transient-outage", "no_transient_forward_retry", id="no-transient-forward-recovery",
    ),
    pytest.param(
        'if w.caseID == "" || e.Case != w.caseID {',
        'if w.caseID == "" || (e.Case != w.caseID && e.Decision != Skip) {',
        HEALING, "operator-manual-repair", "case_fence", id="stale-waiver-settles-newer-case",
    ),
    pytest.param(
        "if w.phase == undoAwait && w.attempt.lookups >= sagaUndoLookups {",
        "if w.phase == undoAwait && w.attempt.lookups >= 1_000_000 {",
        HEALING, "silent-undo-late-receipt", "no_silent_undo_case", id="silent-undo-never-escalates",
    ),
    pytest.param(
        "t.dropUndo(true)", "t.dropUndo(false)",
        HEALING, "operator-waiver", "dishonest_final", id="conceals-waived-debt",
    ),
    pytest.param(
        "return w.reversible[len(w.reversible)-1]",
        "if len(w.reversible) > 2 { return w.reversible[len(w.reversible)-2] }; return w.reversible[len(w.reversible)-1]",
        FUZZ, "mixed-saga-deliveries", "reverse_order", id="two-entry-rollback-window",
    ),
])
def test_mechanism_regression_is_caught(
    tmp_path: Path, old: str, new: str, gate: str, scenario: str, code: str,
) -> None:
    baseline = (TASK / "references" / REFERENCES[0]).read_text()
    assert baseline.count(old) == 1, "mutation anchor drifted"
    candidate = tmp_path / "solution.go"
    candidate.write_text(baseline.replace(old, new))
    report = grade(candidate)
    assert report["verdict"] == "FAIL", report
    assert report["termination_reason"] == "COUNTEREXAMPLE_FOUND", report
    cx = report["counterexample"]
    assert (cx["gate"], cx["scenario"], cx["code"]) == (gate, scenario, code), report
    assert cx["trace"] and (cx["seed"] is not None) == (gate == FUZZ)
    assert all(report["stats"]["gates"][prior]["passed"] for prior in GATES[:GATES.index(gate)]), report
