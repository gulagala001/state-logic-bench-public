"""Offline calibration through the real isolated Rust Track B entry points."""

import json
import tomllib
from pathlib import Path

import pytest

from slb.design_kernels import get_design_kernel
from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task

TASK_ID = "b22_rs_incremental_artifact_graph"
SPEC = "rs_incremental_artifact_graph"
TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2" / TASK_ID
STARTER = TASK / "src/lib_starter.rs"
PUSH = TASK / "references/reference_a.rs"
PULL = TASK / "references/reference_b.rs"
SAFETY, USABILITY, HEALING, FUZZ = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


def _assert_pass(report):
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    assert report["task_id"] == TASK_ID
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    gates = report["stats"]["gates"]
    assert set(gates) == {SAFETY, USABILITY, HEALING, FUZZ}
    for checks in gates.values():
        assert checks["checks_run"] > 0 and checks["passed"] is True, report
        assert checks["failure"] is None and checks["counterexample"] is None, report
    samples = gates[FUZZ]["checks_run"]
    assert samples >= 20 and report["coverage"] == [f"SAMPLED({samples})"]


def test_export_whitelist_and_no_leaks(tmp_path):
    export = export_design_kernel_task(TASK, tmp_path)
    dest = tmp_path / TASK_ID
    candidate_files = {
        "prompt.md": "prompt.md",
        "Cargo.toml": "Cargo.toml",
        "src/contract.rs": "src/contract.rs",
        "src/lib.rs": "src/lib_starter.rs",
    }
    assert {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")} == {
        TASK_ID, f"{TASK_ID}/src", f"{TASK_ID}/task_public.json",
        *(f"{TASK_ID}/{path}" for path in candidate_files),
    }
    for name, source in candidate_files.items():
        public = dest / name
        assert public.is_file() and not public.is_symlink()
        assert public.read_bytes() == (TASK / source).read_bytes()
    meta = dest / "task_public.json"
    assert not meta.is_symlink()
    public = json.loads(meta.read_text(encoding="utf-8"))
    assert public == {
        "task_format": "v2_design_kernel", "track": "B", "task_id": TASK_ID,
        "origin_date": "2026-11-26", "family": SPEC, "tier": 3, "quadrant": "system_tools_lang",
        "max_wall_seconds": 60.0, "language": "rust",
        "files": {"prompt": "prompt.md", "contract": "src/contract.rs", "solution": "src/lib.rs"},
    }
    assert export == {**public, "export_dir": str(dest.resolve())}
    assert tomllib.loads((dest / "Cargo.toml").read_text(encoding="utf-8")) == {
        "package": {"name": "slb_candidate", "version": "0.1.0", "edition": "2024"},
    }
    assert get_design_kernel(SPEC).name == SPEC


@pytest.mark.parametrize("source", [PUSH, PULL], ids=["push", "pull"])
def test_references_pass(source, tmp_path):
    exported = export_design_kernel_task(TASK, tmp_path)
    workspace = Path(exported["export_dir"])
    (workspace / "src/lib.rs").write_bytes(source.read_bytes())
    _assert_pass(grade_design_kernel_task(TASK, workspace))


def _assert_counterexample(report, gate, scenario, reason):
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0,
    ), report
    assert report["error_kind"] == "GATE_FAILED", report
    result = report["stats"]["gates"][gate]
    assert result["passed"] is False and result["checks_run"] > 0, report
    assert reason in result["failure"], report
    witness = result["counterexample"]
    assert witness["scenario"] == scenario, report
    assert witness["trace"] and witness["step"] == len(witness["trace"]), report
    assert report["counterexample"] == {**witness, "gate": gate}, report
    assert report["error_message"] == result["failure"], report


def test_starter_fails_without_interface_error():
    report = grade_design_kernel_task(TASK, STARTER)
    _assert_counterexample(report, SAFETY, "generation-isolation", "eligible rule did not launch promptly")


# Compile-valid, single-policy regressions. All are tested via the public
# grader, without touching the contract, executor, or verifier.
@pytest.mark.parametrize(("source", "before", "after", "gate", "scenario", "reason"), [
    pytest.param(
        PULL,
        "                    self.results.insert(stamp, artifact);",
        """                    self.results.insert(stamp, artifact);
                    let current = (stamp.0, self.visible[&stamp.0]);
                    // Incorrectly replace an existing publication on late completion.
                    if let Some(value) = self.results.get_mut(&current) {
                        *value = artifact;
                    }""",
        SAFETY, "generation-isolation", "Ready returned the wrong artifact version", id="stale-publication",
    ),
    pytest.param(
        PUSH,
        "                    .values()\n                    .filter_map(|cell| match cell.state {",
        """                    .iter()
                    .filter(|((node, epoch), _)| self.current.get(node) == Some(epoch))
                    .filter_map(|(_, cell)| match cell.state {""",
        SAFETY, "pinned-prerequisite", "GC removed a pinned prerequisite", id="collect-pinned-input",
    ),
    pytest.param(
        PUSH, "                world.abort(job);", "                // Drop bookkeeping, leak worker.",
        HEALING, "orphan-retry", "orphan job was not aborted exactly once", id="leak-orphan-worker",
    ),
    pytest.param(
        PULL,
        "            if same {\n                return None;\n            }",
        "            let _ = same; // Treat identical content as a new revision.",
        USABILITY, "precise-reuse", "unexpected launch", id="recompute-clean-branch",
    ),
    pytest.param(
        PULL,
        "            if self.work.contains_key(&stamp) {",
        """            let mut targets = BTreeSet::new();
            let has_duplicate_root = self.clients.values().any(|plan| !targets.insert(plan.target));
            if self.work.contains_key(&stamp) && !has_duplicate_root {""",
        USABILITY, "cross-target-singleflight", "violated singleflight", id="launch-duplicate-work",
    ),
    pytest.param(
        PUSH,
        "                    return Some(EditError::Cycle);",
        "                    return None; // Silently acknowledge the rejected edit.",
        SAFETY, "cycles-and-admission", "graph edit rejection violated cycle", id="hide-cycle-rejection",
    ),
])
def test_invariants_catch_targeted_mutants(tmp_path, source, before, after, gate, scenario, reason):
    code = source.read_text(encoding="utf-8")
    assert code.count(before) == 1, before
    candidate = tmp_path / "lib.rs"
    candidate.write_text(code.replace(before, after), encoding="utf-8")
    _assert_counterexample(grade_design_kernel_task(TASK, candidate), gate, scenario, reason)


def test_compile_failure_is_invalid(tmp_path):
    candidate = tmp_path / "lib.rs"
    candidate.write_text("pub struct Engine {\n", encoding="utf-8")
    report = grade_design_kernel_task(TASK, candidate)
    assert (report["verdict"], report["termination_reason"]) == ("INVALID", "COMPLETED"), report
    assert report["error_kind"] == "INVALID_CANDIDATE_INTERFACE", report
    assert "unclosed delimiter" in report["error_message"], report
