"""Track B black-box calibration and the Rust export's public/private boundary."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/b23_rs_lsm_compaction_snapshot_mvcc_arbiter"
LEV = TASK / "references/reference_leveled.rs"
TIER = TASK / "references/reference_epoch_tiered.rs"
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


@pytest.mark.parametrize("candidate", [LEV, TIER], ids=["leveled", "epoch-tiered"])
def test_reference_grades_locally(candidate: Path) -> None:
    report = _cli("grade", "--task", TASK, "--track", "B", "--candidate", candidate)
    assert report["verdict"] == "PASS", report
    assert report["score"] == 1
    assert report["termination_reason"] == "COMPLETED"
    assert report["official_eligible"] is False
    gates = report["stats"]["gates"]
    assert set(gates) == {SAFETY, USABILITY, HEALING, FUZZ}
    assert all(result["passed"] for result in gates.values())
    assert gates[FUZZ]["checks_run"] >= 20
    assert f'SAMPLED({gates[FUZZ]["checks_run"]})' in report["coverage"]


def test_export_is_allowlisted(tmp_path: Path) -> None:
    _cli("export", "--task", TASK, "--track", "B", "--out", tmp_path)
    exported = tmp_path / TASK.name
    expected = {
        "prompt.md": "prompt.md", "Cargo.toml": "Cargo.toml",
        "src/contract.rs": "src/contract.rs", "src/lib.rs": "src/lib_starter.rs",
    }
    assert {p.relative_to(exported).as_posix() for p in exported.rglob("*") if p.is_file()} == {
        *expected, "task_public.json",
    }
    for dst, src in expected.items():
        assert (exported / dst).read_bytes() == (TASK / src).read_bytes()
    public = json.loads((exported / "task_public.json").read_text())
    assert public["files"] == {"prompt": "prompt.md", "contract": "src/contract.rs", "solution": "src/lib.rs"}
    assert public["language"] == "rust"
    assert public["quadrant"] == "system_tools_lang"
    assert public["origin_date"] == "2026-11-27"
    assert public["tier"] == 3
    assert {"design_kernel_spec", "private_anchor", "gates", "seed"}.isdisjoint(public)
    assert 10 <= len((exported / "prompt.md").read_text().splitlines()) <= 14


# Each patch removes a mechanism from a known-good design. The grading oracle
# never sees these symbols; it must explain the failure through host effects.
@pytest.mark.parametrize("old,new,gate,scenario,code", [
    pytest.param(
        "let mut cuts: BTreeSet<_> = self.snapshots.values().map(|lease| lease.cut).collect();",
        "let mut cuts = BTreeSet::new();",
        SAFETY, "pinned-history", "snapshot_history_lost", id="drops-pinned-history",
    ),
    pytest.param(
        "if exposes_value {",
        "if exposes_value && winner.row.value.is_some() {",
        SAFETY, "tombstone-shadow", "tombstone_resurrection", id="drops-tombstone-shadow",
    ),
    pytest.param(
        "        self.reap(output, world);",
        "        if ok { self.reap(output, world); }",
        HEALING, "failed-output", "orphan_file_leaked", id="leaks-failed-output",
    ),
    pytest.param(
        "let slots = self.config.worker_slots;",
        "let slots = self.config.worker_slots.min(1);",
        USABILITY, "independent-progress", "independent_ranges_serialized", id="serializes-workers",
    ),
    pytest.param(
        "if occupancy >= self.config.l0_capacity {",
        "if !self.running.is_empty() || occupancy >= self.config.l0_capacity {",
        USABILITY, "independent-progress", "healthy_write_blocked", id="blocks-healthy-writes",
    ),
    pytest.param(
        ".retain(|_, lease| self.now - lease.used < self.config.snapshot_idle);",
        ".retain(|_, _| true);",
        HEALING, "silent-and-active-views", "pinned_history_amplification", id="never-reaps-silent-snapshot",
    ),
    pytest.param(
        "        self.reap(output, world);",
        "        if ok && output.is_some_and(|f| world.exists(f) "
        "&& !world.manifest().iter().any(|table| table.id == f)) {\n"
        "            world.edit(&[], output); return;\n"
        "        }\n"
        "        self.reap(output, world);",
        SAFETY, "cancel-replacement", "stale_publication", id="installs-late-cancelled-output",
    ),
    pytest.param(
        "if let Some(target) = urgent.filter(|s| s.first <= s.last).map(Bounds::of) {",
        "if let Some(target) = urgent.filter(|_| false).map(Bounds::of) {",
        USABILITY, "urgent-priority", "urgent_range_starved", id="ignores-urgent-range",
    ),
])
def test_mechanism_regression_is_caught(
    tmp_path: Path, old: str, new: str, gate: str, scenario: str, code: str,
) -> None:
    baseline = LEV.read_text()
    assert baseline.count(old) == 1, "mutation anchor drifted"
    assert old != new
    mutant = tmp_path / "mutant.rs"
    mutant.write_text(baseline.replace(old, new))
    report = _cli("grade", "--task", TASK, "--track", "B", "--candidate", mutant)
    assert report["verdict"] == "FAIL", report
    assert report["termination_reason"] == "COUNTEREXAMPLE_FOUND", report
    result = report["stats"]["gates"][gate]
    assert result["passed"] is False, result
    assert (result["counterexample"]["scenario"], result["counterexample"]["code"]) == (scenario, code), result
