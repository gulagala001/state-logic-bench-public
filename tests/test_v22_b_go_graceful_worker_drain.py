"""Offline calibration of the first v2.2 Go design kernel."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task

ID = "b22_go_graceful_worker_drain_controller"
TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2" / ID
STARTER = TASK / "solution_starter.go"
REFERENCE_A = TASK / "references/reference_a.go"
REFERENCE_B = TASK / "references/reference_b.go"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)
PUBLIC = {
    "task_format": "v2_design_kernel", "track": "B", "language": "go", "task_id": ID,
    "origin_date": "2026-11-26", "family": "go_graceful_worker_drain", "tier": 3,
    "quadrant": "system_tools_lang", "max_wall_seconds": 90.0,
    "files": {"prompt": "prompt.md", "contract": "contract.go", "solution": "solution.go"},
}


@pytest.fixture(scope="module", autouse=True)
def _share_go_build_cache():
    # The isolated worker has a fresh HOME on every invocation. Reuse Go's
    # own content-addressed cache across the many real builds in this module.
    with pytest.MonkeyPatch.context() as patch:
        if not os.environ.get("GOCACHE"):
            cache = subprocess.run(
                ["go", "env", "GOCACHE"], check=True, capture_output=True, text=True, timeout=10,
            ).stdout.strip()
            patch.setenv("GOCACHE", cache)
        yield


def _cli(*args):
    command = [str(Path(sys.executable).with_name("slb")), *map(str, args)]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=105)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def _assert_pass(report):
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    assert report["task_id"] == ID
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for result in gates.values():
        assert result["checks_run"] > 0
        assert result == {"passed": True, "checks_run": result["checks_run"],
                          "failure": None, "counterexample": None}
    count = gates[FUZZ]["checks_run"]
    assert count >= 20
    assert report["coverage"] == [f"SAMPLED({count})"]


def _assert_gate_failure(report, gate, scenario, reason):
    assert (report["verdict"], report["termination_reason"], report["score"], report["error_kind"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0, "GATE_FAILED",
    ), report
    result = report["stats"]["gates"][gate]
    assert result["passed"] is False and result["checks_run"] > 0, report
    assert reason in (result["failure"] or ""), report
    witness = result["counterexample"]
    assert witness["scenario"] == scenario and witness["trace"], report
    return witness


def test_export_whitelist_and_no_private_artifacts(tmp_path):
    root = tmp_path / "export"
    dest = root / ID
    exported = export_design_kernel_task(TASK, root)
    assert exported == {**PUBLIC, "export_dir": str(dest.resolve())}
    mapping = {"prompt.md": "prompt.md", "go.mod": "go.mod", "contract.go": "contract.go",
               "solution.go": "solution_starter.go"}
    assert {p.relative_to(root).as_posix() for p in root.rglob("*")} == {
        ID, *(f"{ID}/{name}" for name in (*mapping, "task_public.json")),
    }
    for name, source in mapping.items():
        path = dest / name
        assert path.is_file() and not path.is_symlink()
        assert path.read_bytes() == (TASK / source).read_bytes()
    metadata = dest / "task_public.json"
    assert not metadata.is_symlink()
    assert json.loads(metadata.read_text(encoding="utf-8")) == PUBLIC
    assert (dest / "go.mod").read_text(encoding="utf-8").split() == [
        "module", "slb_b22_go_drain", "go", "1.22",
    ]
    with pytest.raises(FileExistsError):
        export_design_kernel_task(TASK, root)


@pytest.mark.parametrize("reference", [REFERENCE_A, REFERENCE_B], ids=lambda p: p.stem)
def test_two_independent_references_pass(reference):
    _assert_pass(grade_design_kernel_task(TASK, reference))


def test_starter_fails_post_drain_admission():
    report = grade_design_kernel_task(TASK, STARTER)
    witness = _assert_gate_failure(report, SAFETY, "closed-admission", "unexpected submit reply")
    assert witness["trace"][-1]["request"]["event"] == {"op": "submit", "id": "too late"}


def test_compile_error_is_invalid(tmp_path):
    candidate = tmp_path / "broken.go"
    candidate.write_text("package main\nfunc NewPool(\n", encoding="utf-8")
    report = grade_design_kernel_task(TASK, candidate)
    assert (report["verdict"], report["termination_reason"], report["error_kind"]) == (
        "INVALID", "COMPLETED", "INVALID_CANDIDATE_INTERFACE",
    ), report
    assert "go build failed" in report["error_message"], report


def test_cli_grade_from_exported_workspace(tmp_path):
    exported = _cli("export", "--task", TASK, "--out", tmp_path / "export")
    workspace = Path(exported["export_dir"])
    (workspace / "solution.go").write_bytes(REFERENCE_B.read_bytes())
    out = tmp_path / "report.json"
    report = _cli("grade", "--task", TASK, "--candidate", workspace, "--out", out, "--fail-on-non-pass")
    _assert_pass(report)
    assert json.loads(out.read_text(encoding="utf-8")) == report


# Each mutant keeps the public contract and harness intact. Check the first
# failing gate, so an accidental build or protocol error cannot count as a kill.
@pytest.mark.parametrize(("before", "after", "gate", "scenario", "reason"), [
    pytest.param(
        "func (p *lockedPool) submit(id string) bool {\n\tif p.phase != phaseRunning {",
        "func (p *lockedPool) submit(id string) bool {\n\tif p.phase == phaseStopped || p.phase == phaseForceStopped {",
        SAFETY, "closed-admission", "unexpected submit reply", id="admit-while-draining",
    ),
    pytest.param(
        "\tdelete(p.active, id)\n\tp.settleShutdown()",
        "\tif outcome != \"failed\" { delete(p.active, id) }\n\tp.settleShutdown()",
        USABILITY, "capacity-and-recovery", "unexpected claim reply", id="leak-slot-on-worker-failure",
    ),
    pytest.param(
        "p.beginEscalation(p.drainDeadline)", "p.beginEscalation(p.now)",
        HEALING, "jump-over-grace", "unexpected inspect reply", id="restart-grace-on-late-clock",
    ),
    pytest.param(
        "if _, active := p.active[id]; !active {",
        "if _, active := p.active[id]; !active && p.phase != phaseForceStopped {",
        HEALING, "deadline-and-late-reports", "unexpected inspect reply", id="count-late-report-after-cutoff",
    ),
    pytest.param(
        "if _, duplicate := p.accepted[id]; duplicate {",
        "if _, active := p.active[id]; active || p.queued[id] != nil {",
        FUZZ, "concurrent-interleaving", "no legal linearization", id="recycle-settled-id",
    ),
])
def test_targeted_mutants_fail(tmp_path, before, after, gate, scenario, reason):
    code = REFERENCE_A.read_text(encoding="utf-8")
    assert code.count(before) == 1, before
    candidate = tmp_path / "solution.go"
    candidate.write_text(code.replace(before, after, 1), encoding="utf-8")
    report = grade_design_kernel_task(TASK, candidate)
    witness = _assert_gate_failure(report, gate, scenario, reason)
    assert report["counterexample"] == {**witness, "gate": gate}, report
    gates = report["stats"]["gates"]
    assert all(gates[name]["passed"] for name in GATES[:GATES.index(gate)]), report
