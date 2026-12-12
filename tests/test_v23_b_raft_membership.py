"""Offline evidence for the v2.3 replicated registry design kernel."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from slb.design_kernels import get_design_kernel

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/b23_go_raft_joint_membership_snapshot_arbiter"
JOINT = TASK / "references/reference_joint.go"
SINGLE = TASK / "references/reference_single.go"
SAFETY = "gate1_safety"
USABILITY = "gate2_usability"
HEALING = "gate3_self_healing"
FUZZ = "gate4_fuzz_interleaving"


def _cli(*args: str | Path) -> dict:
    run = subprocess.run(
        [sys.executable, "-m", "slb.cli", *map(str, args)],
        cwd=ROOT, text=True, capture_output=True, timeout=105, check=False,
    )
    assert run.returncode == 0, (run.stdout, run.stderr)
    return json.loads(run.stdout)


@pytest.mark.parametrize("candidate", [JOINT, SINGLE], ids=["joint-consensus", "single-server-change"])
def test_reference_grades_locally(candidate: Path) -> None:
    report = _cli("grade", "--task", TASK, "--track", "B", "--candidate", candidate)
    assert report["verdict"] == "PASS", report
    assert report["score"] == 1
    assert report["termination_reason"] == "COMPLETED"
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    gates = report["stats"]["gates"]
    assert set(gates) == {SAFETY, USABILITY, HEALING, FUZZ}
    assert all(result["passed"] for result in gates.values())
    assert gates[FUZZ]["checks_run"] >= 20
    assert f'SAMPLED({gates[FUZZ]["checks_run"]})' in report["coverage"]


def test_export_is_exactly_the_public_port(tmp_path: Path) -> None:
    _cli("export", "--task", TASK, "--track", "B", "--out", tmp_path)
    export = tmp_path / TASK.name
    assets = {
        "prompt.md": "prompt.md", "contract.go": "contract.go", "go.mod": "go.mod",
        "solution.go": "solution_starter.go",
    }
    assert set(path.name for path in export.iterdir()) == {*assets, "task_public.json"}
    for dest, source in assets.items():
        assert (export / dest).read_bytes() == (TASK / source).read_bytes()
    public = json.loads((export / "task_public.json").read_text())
    assert public["files"] == {"prompt": "prompt.md", "contract": "contract.go", "solution": "solution.go"}
    assert public["language"] == "go"
    assert public["tier"] == 3
    assert public["quadrant"] == "distributed_physical_control"
    assert public["origin_date"] == "2026-11-27"
    assert {"private_anchor", "design_kernel_spec", "gates"}.isdisjoint(public)
    assert 10 <= len((export / "prompt.md").read_text().splitlines()) <= 14


# Mutate one mechanism at a time in a known-good binary. Both the candidate and
# the regressions otherwise pass through the same Go build and isolated world.
def _replace_once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, "mutation anchor drifted"
    return text.replace(old, new, 1)


def _evaluate_variant(tmp_path: Path, text: str) -> dict:
    for name in ("go.mod", "contract.go", "harness_main.go"):
        shutil.copyfile(TASK / name, tmp_path / name)
    (tmp_path / "solution.go").write_text(text)
    return get_design_kernel("go_raft_membership_snapshot").evaluate_workspace(tmp_path, seed=20261124)


@pytest.mark.parametrize("candidate,old,new,gate,scenario,code", [
    pytest.param(
        JOINT, 'func (n *jointNode) onClient(req Request) {',
        """func (n *jointNode) onClient(req Request) {
	if req.Op == "read" {
		value, found := n.values[req.Key]
		n.result(Result{ID: req.ID, OK: true, Found: found, Value: value})
		return
	}""",
        SAFETY, "stale-leader-replay", "MINORITY_READ", id="replica-local-read",
    ),
    pytest.param(
        JOINT, '\t\tn.pending[req.ID], n.waiting[i] = true, req.ID',
        """		if req.Op == "write" {
			n.result(Result{ID: req.ID, OK: true})
		} else {
			n.pending[req.ID], n.waiting[i] = true, req.ID
		}""",
        SAFETY, "stale-leader-replay", "MINORITY_WRITE", id="premature-ack",
    ),
    pytest.param(
        JOINT, 'return jointMajority(r.Old, has) && (len(r.New) == 0 || jointMajority(r.New, has))',
        'if len(r.New) != 0 { return jointMajority(r.New, has) }; return jointMajority(r.Old, has)',
        SAFETY, "stale-leader-replay", "MINORITY_RESIZE", id="new-quorum-only-during-transition",
    ),
    pytest.param(
        JOINT, 'len(target) == 0 || n.resize != nil',
        '!jointEqual(target, n.active.Old) || n.resize != nil',
        USABILITY, "rolling-replacement", "RESIZE_UNAVAILABLE", id="fixed-voter-roster",
    ),
    pytest.param(
        JOINT, 'case "read", "write":\n\t\ti := n.append',
        """case "read", "write":
		if len(n.waiting) != 0 {
			n.result(Result{ID: req.ID})
			return
		}
		i := n.append""",
        USABILITY, "rolling-replacement", "CONCURRENT_WRITES_UNAVAILABLE", id="single-flight-rejection",
    ),
    pytest.param(
        JOINT, 'if m.Image == nil {', 'if true || m.Image == nil {',
        HEALING, "compacted-new-voter", "SNAPSHOT_CATCHUP", id="missing-snapshot-install",
    ),
    pytest.param(
        JOINT, 'through-n.disk.Base.Index >= jointCompact', 'false',
        HEALING, "compacted-new-voter", "DURABLE_HISTORY_UNBOUNDED", id="unbounded-retention",
    ),
    pytest.param(
        JOINT, 'if image.Index > n.disk.Commit {', 'if image.Index != 0 {',
        HEALING, "compacted-new-voter", "APPLIED_ROLLBACK", id="replayed-snapshot-rolls-back",
    ),
])
def test_mechanism_regression_is_caught(
    tmp_path: Path, candidate: Path, old: str, new: str, gate: str, scenario: str, code: str,
) -> None:
    text = _replace_once(candidate.read_text(), old, new)
    result = _evaluate_variant(tmp_path, text)[gate]
    assert result["passed"] is False, result
    failure = result["counterexample"]
    assert (failure["scenario"], failure["code"]) == (scenario, code), result
