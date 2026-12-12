"""Offline acceptance of the new Go Track B task and its counterexamples."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from slb.design_kernels import get_design_kernel

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/b23_go_multi_region_failover_fencing_director"
SNAPSHOT = TASK / "references/reference_snapshot.go"
JOURNAL = TASK / "references/reference_journal.go"
SAFETY = "gate1_safety"
USABILITY = "gate2_usability"
HEALING = "gate3_self_healing"
FUZZ = "gate4_fuzz_interleaving"


def cli(*args: str | Path) -> dict:
    run = subprocess.run([sys.executable, "-m", "slb.cli", *map(str, args)], cwd=ROOT,
                         text=True, capture_output=True, timeout=105, check=False)
    assert run.returncode == 0, (run.stdout, run.stderr)
    return json.loads(run.stdout)


@pytest.mark.parametrize("candidate", [SNAPSHOT, JOURNAL], ids=["regional-snapshots", "journal-prefixes"])
def test_reference_grades_locally(candidate: Path) -> None:
    report = cli("grade", "--task", TASK, "--track", "B", "--candidate", candidate)
    assert report["verdict"] == "PASS", report
    assert report["score"] == 1
    assert report["termination_reason"] == "COMPLETED"
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    gates = report["stats"]["gates"]
    assert set(gates) == {SAFETY, USABILITY, HEALING, FUZZ}
    assert all(result["passed"] for result in gates.values())
    assert gates[FUZZ]["checks_run"] >= 20
    assert report["coverage"] == [f'SAMPLED({gates[FUZZ]["checks_run"]})']


def test_export_has_only_the_public_port(tmp_path: Path) -> None:
    cli("export", "--task", TASK, "--track", "B", "--out", tmp_path)
    exported = tmp_path / TASK.name
    assets = {"prompt.md": "prompt.md", "contract.go": "contract.go", "go.mod": "go.mod",
              "solution.go": "solution_starter.go"}
    assert {p.name for p in exported.iterdir()} == {*assets, "task_public.json"}
    for dest, source in assets.items():
        assert (exported / dest).read_bytes() == (TASK / source).read_bytes()
    public = json.loads((exported / "task_public.json").read_text())
    assert public["files"] == {"prompt": "prompt.md", "contract": "contract.go", "solution": "solution.go"}
    assert public["language"] == "go"
    assert public["tier"] == 3
    assert public["quadrant"] == "distributed_physical_control"
    assert public["origin_date"] == "2026-11-27"
    assert {"private_anchor", "design_kernel_spec", "gates", "references", "sources"}.isdisjoint(public)
    assert 10 <= len((exported / "prompt.md").read_text().splitlines()) <= 14
    # The exported starter really compiles without the hidden harness.
    run = subprocess.run(["go", "test", "./..."], cwd=exported, capture_output=True, text=True, timeout=65)
    assert run.returncode == 0, (run.stdout, run.stderr)


@pytest.mark.parametrize("base,old,new,gate,scenario,code", [
    pytest.param(
        SNAPSHOT, "\td.writes = map[string]inFlight{}", "",
        SAFETY, "late_old_primary", "UNFENCED_COMMIT", id="aba-after-failback",
    ),
    pytest.param(
        SNAPSHOT, "s.image.rev == d.head\n}", "s.image.rev <= d.head\n}",
        SAFETY, "history_before_promotion", "STALE_PROMOTION", id="promote-lagging-replica",
    ),
    pytest.param(
        JOURNAL, "cut > r.cut", "cut > 0",
        SAFETY, "late_old_primary", "WRONG_LOCAL_IMAGE", id="replayed-copy-rolls-back",
    ),
    pytest.param(
        SNAPSHOT, "if e.Region == d.owner && !d.drain {", """if e.Region == d.owner && !d.drain && func() bool {
        for _, site := range d.sites {
            if site.down { return false }
        }
        return true
    }() {""",
        USABILITY, "ordinary_and_single_backup_loss", "WRITE_UNAVAILABLE", id="all-regions-required",
    ),
    pytest.param(
        JOURNAL, "p.bad && now-p.badAt >= 680 && now-d.lastProgress >= 680", "p.bad",
        USABILITY, "brief_noise", "PRIMARY_FLAPPED", id="fail-on-one-bad-probe",
    ),
    pytest.param(
        JOURNAL, "!failure && now-d.lastProgress >= 940", "!failure && p.bad",
        HEALING, "silent_write_blackhole", "GREEN_BLACKHOLE_NOT_FAILED_OVER", id="only-trust-probes",
    ),
    pytest.param(
        SNAPSHOT, "if d.sites[d.target].down || (d.drain && now >= d.by) {", "if d.sites[d.target].down && !d.drain {",
        HEALING, "target_fails_mid_drain", "WRITE_UNAVAILABLE", id="never-unseal-drain",
    ),
    pytest.param(
        JOURNAL, "for i := len(d.roster) - 1; i >= 0; i-- {",
        "if d.move.sealed { return }; for i := len(d.roster) - 1; i >= 0; i-- {",
        HEALING, "emergency_beats_stalled_move", "EMERGENCY_BLOCKED_BY_MOVE", id="planned-move-blocks-emergency",
    ),
    pytest.param(
        JOURNAL, "e.Region == d.writer && !d.move.sealed", "e.Region == d.writer",
        HEALING, "planned_move_under_arrivals", "MOVE_STARVED_BY_NEW_ARRIVALS", id="drain-still-admits-endless-work",
    ),
    pytest.param(
        JOURNAL, "d.transfers[e.ID] = r.cut", "if e.Region == d.writer { d.transfers[e.ID] = r.cut }",
        FUZZ, "interleaved-handoff", "WRONG_LOCAL_IMAGE", id="standby-cannot-relay-a-copy",
    ),
])
def test_directional_regressions(tmp_path: Path, base: Path, old: str, new: str,
                                 gate: str, scenario: str, code: str) -> None:
    source = base.read_text()
    assert source.count(old) == 1, "mutation anchor drifted"
    source = source.replace(old, new, 1)
    if code == "UNFENCED_COMMIT":
        # Region-only fencing also retains the pending entries across handoff.
        guard = "w.prepared && w.generation == d.lease && e.Region == d.owner"
        assert source.count(guard) == 1
        source = source.replace(guard, "w.prepared && e.Region == d.owner", 1)
        active = "if len(d.writes) == 0 {"
        assert source.count(active) == 1
        source = source.replace(active, """if func() bool {
            for _, req := range d.writes { if req.generation == d.lease { return false } }
            return true
        }() {""", 1)
    for name in ("go.mod", "contract.go", "harness_main.go"):
        shutil.copyfile(TASK / name, tmp_path / name)
    (tmp_path / "solution.go").write_text(source)
    gates = get_design_kernel("go_multi_region_failover").evaluate_workspace(tmp_path, seed=20261124)
    assert next((name for name, result in gates.items() if not result["passed"]), None) == gate, gates
    failure = gates[gate]["counterexample"]
    assert failure["scenario"] == scenario, failure
    assert failure["code"] == code, failure
    if gate == FUZZ:
        assert isinstance(failure["seed"], int)
