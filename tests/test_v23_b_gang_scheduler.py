"""CLI-level calibration: real Rust binaries, physical counterexamples, safe export."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/b23_rs_distributed_scheduler_preemption_gang_arbiter"
RESERVATION = TASK / "references/reference_reservation_window.rs"
RECONCILER = TASK / "references/reference_aging_reconciler.rs"
SAFETY = "gate1_safety"
USABILITY = "gate2_usability"
HEALING = "gate3_self_healing"
FUZZ = "gate4_fuzz_interleaving"


def _cli(*args: str | Path) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "slb.cli", *map(str, args)], cwd=ROOT,
        text=True, capture_output=True, timeout=75, check=False,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


def _grade(candidate: Path) -> dict:
    return _cli("grade", "--task", TASK, "--track", "B", "--candidate", candidate)


@pytest.mark.parametrize("candidate", [RESERVATION, RECONCILER], ids=["reservation-window", "aging-reconciler"])
def test_reference_passes_all_gates(candidate: Path) -> None:
    report = _grade(candidate)
    assert report["verdict"] == "PASS", report
    assert report["score"] == 1
    assert report["termination_reason"] == "COMPLETED"
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    gates = report["stats"]["gates"]
    assert set(gates) == {SAFETY, USABILITY, HEALING, FUZZ}
    assert all(gate["passed"] for gate in gates.values())
    assert gates[FUZZ]["checks_run"] >= 20
    assert f'SAMPLED({gates[FUZZ]["checks_run"]})' in report["coverage"]


# Each mutant replaces a single policy decision in a passing, runnable Rust
# reference. A compilation error, bridge error or unrelated gate failure does
# not count as killing it. All gates still see the unmodified event stream.
@pytest.mark.parametrize(("edits", "gate", "scenario", "reason"), [
    pytest.param(
        [("if crew.len() == req.width {", "if !crew.is_empty() {")],
        SAFETY, "atomic-width-and-completion", "non-atomic or non-distinct", id="partial-launch",
    ),
    pytest.param(
        [
            ("if fits(free, req.worker) {\n                crew.push(h.machine);",
             "if fits(free, req.worker) || self.window.as_ref().is_some_and(|w| "
             "w.job == job && w.target.contains(&h.machine)) {\n                crew.push(h.machine);"),
            # Allow the bad allocation to reach the host instead of panicking
            # in the mutant's now-overcommitted local counters.
            ("h.free.cpu -= worker.cpu;", "h.free.cpu = h.free.cpu.saturating_sub(worker.cpu);"),
            ("h.free.gpu -= worker.gpu;", "h.free.gpu = h.free.gpu.saturating_sub(worker.gpu);"),
        ],
        SAFETY, "grace-before-reuse", "physical capacity exceeded", id="optimistic-slot-reuse",
    ),
    pytest.param(
        [("const DRAIN: u64 = 6;", "const DRAIN: u64 = 0;")],
        SAFETY, "grace-before-reuse", "before a responsive checkpoint", id="no-checkpoint-grace",
    ),
    pytest.param(
        [("let success = intact && r.slots.values().all(|&s| s == Slot::Finished);",
          "let success = intact && r.slots.values().any(|&s| s == Slot::Finished);")],
        SAFETY, "atomic-width-and-completion", "without all current workers", id="one-worker-success",
    ),
    pytest.param(
        [("w.job != job && w.target.contains(&h.machine)", "w.job != job")],
        USABILITY, "short-stream-with-backfill", "did not start", id="global-reservation",
    ),
    pytest.param(
        [("const RESERVE_AFTER: u64 = 8;", "const RESERVE_AFTER: u64 = u64::MAX;")],
        USABILITY, "short-stream-with-backfill", "starved a feasible large gang", id="strict-opportunism",
    ),
    pytest.param(
        [("|| r.stop_at.is_some_and(|at| self.now >= at)", "")],
        HEALING, "stalled-checkpoint", "feasible job 3 did not start", id="infinite-drain",
    ),
    pytest.param(
        [("h.last = h.last.max(observed_at);", "h.last = self.now;")],
        HEALING, "silence-and-delayed-messages", "stranded the rest", id="stale-heartbeat-renews",
    ),
    pytest.param(
        [("self.runs.get_mut(&job).filter(|r| r.attempt == attempt)", "self.runs.get_mut(&job)")],
        SAFETY, "grace-before-reuse", "without all current workers", id="stale-attempt-completion",
    ),
])
def test_directed_counterexamples(
    tmp_path: Path, edits: list[tuple[str, str]], gate: str, scenario: str, reason: str,
) -> None:
    candidate = tmp_path / "candidate.rs"
    source = RESERVATION.read_text()
    for before, after in edits:
        assert source.count(before) == 1
        source = source.replace(before, after, 1)
    candidate.write_text(source)
    report = _grade(candidate)
    assert report["verdict"] == "FAIL", report
    assert report["termination_reason"] == "COUNTEREXAMPLE_FOUND", report
    assert report["error_kind"] == "GATE_FAILED", report
    outcome = report["stats"]["gates"][gate]
    assert not outcome["passed"], report
    assert outcome["counterexample"]["scenario"] == scenario, outcome
    assert reason in outcome["failure"], outcome
    assert outcome["counterexample"]["trace"], outcome


def test_export_is_allowlisted(tmp_path: Path) -> None:
    _cli("export", "--task", TASK, "--track", "B", "--out", tmp_path)
    exported = tmp_path / TASK.name
    allowed = {
        "prompt.md": "prompt.md", "Cargo.toml": "Cargo.toml",
        "src/contract.rs": "src/contract.rs", "src/lib.rs": "src/lib_starter.rs",
    }
    assert {p.relative_to(exported).as_posix() for p in exported.rglob("*") if p.is_file()} == {
        *allowed, "task_public.json",
    }
    for dst, src in allowed.items():
        assert (exported / dst).read_bytes() == (TASK / src).read_bytes()
    public = json.loads((exported / "task_public.json").read_text())
    assert set(public) == {"task_format", "track", "task_id", "origin_date", "family", "tier",
                           "quadrant", "max_wall_seconds", "language", "files"}
    assert public["files"] == {"prompt": "prompt.md", "contract": "src/contract.rs", "solution": "src/lib.rs"}
    assert public["language"] == "rust"
    assert public["quadrant"] == "distributed_physical_control"
    assert public["origin_date"] == "2026-11-27"
    assert public["tier"] == 3
    assert 10 <= len((exported / "prompt.md").read_text().splitlines()) <= 14
