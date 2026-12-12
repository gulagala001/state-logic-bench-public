"""Offline calibration for the Rust segmented-log design kernel."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import grade_design_kernel_task

ID = "b22_rs_segmented_log_compactor"
TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2" / ID
STARTER = TASK / "src/lib_starter.rs"
EPOCH = TASK / "references/reference_epoch_gc.rs"
REFCOUNT = TASK / "references/reference_refcount_compactor.rs"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)
PUBLIC = {
    "task_format": "v2_design_kernel", "track": "B", "language": "rust", "task_id": ID,
    "origin_date": "2026-11-26", "family": "rs_segmented_log_compactor", "tier": 3,
    "quadrant": "system_tools_lang", "max_wall_seconds": 60.0,
    "files": {"prompt": "prompt.md", "contract": "src/contract.rs", "solution": "src/lib.rs"},
}


def _cli(*args):
    # Use the installed console script next to this test's Python executable.
    result = subprocess.run(
        [str(Path(sys.executable).with_name("slb")), *map(str, args)],
        capture_output=True, text=True, encoding="utf-8", timeout=90,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def _assert_pass(report):
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "PASS", "COMPLETED", 1,
    ), report
    assert report["task_id"] == ID
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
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


def test_cli_export_contains_only_public_files(tmp_path):
    exported = _cli("export", "--task", TASK, "--out", tmp_path)
    dest = tmp_path / ID
    assert exported == {**PUBLIC, "export_dir": str(dest.resolve())}
    # Include directories and dotfiles so this catches leaked private artifacts,
    # even empty directories or hidden staging leftovers.
    assert {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")} == {
        ID, f"{ID}/src", f"{ID}/prompt.md", f"{ID}/Cargo.toml", f"{ID}/src/contract.rs",
        f"{ID}/src/lib.rs", f"{ID}/task_public.json",
    }
    for public, source in (
        ("prompt.md", "prompt.md"), ("Cargo.toml", "Cargo.toml"),
        ("src/contract.rs", "src/contract.rs"), ("src/lib.rs", "src/lib_starter.rs"),
    ):
        path = dest / public
        assert path.is_file() and not path.is_symlink()
        assert path.read_bytes() == (TASK / source).read_bytes()
    metadata = dest / "task_public.json"
    assert not metadata.is_symlink()
    assert json.loads(metadata.read_text(encoding="utf-8")) == PUBLIC


def _assert_failure(report):
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0,
    ), report
    assert report["error_kind"] == "GATE_FAILED", report


@pytest.mark.parametrize("candidate", [EPOCH, REFCOUNT], ids=lambda p: p.stem)
def test_two_independent_references_pass(candidate):
    _assert_pass(grade_design_kernel_task(TASK, candidate))


def _assert_counterexample(report, gate, scenario, reason):
    result = report["stats"]["gates"][gate]
    assert result["passed"] is False, report
    assert result["checks_run"] > 0, report
    assert reason in (result["failure"] or ""), report
    witness = result["counterexample"]
    assert witness and witness["trace"], report
    assert witness["scenario"] == scenario, report
    return result


def test_starter_fails_safety_and_usability():
    report = grade_design_kernel_task(TASK, STARTER)
    _assert_failure(report)
    for gate, scenario in ((SAFETY, "pinned-history"), (USABILITY, "reader-does-not-block-gc")):
        _assert_counterexample(report, gate, scenario, "put must append exactly one record")


# Each edit leaves a complete, compile-valid candidate with one policy error.
# Assertions use the grader's public counterexamples, not changes to the harness.
@pytest.mark.parametrize(("source", "before", "after", "gate", "scenario", "reason"), [
    pytest.param(
        EPOCH,
        ".filter(|s| *s != head && !pinned.contains(s))",
        ".filter(|s| *s != head) // treat pinned sealed segments as eligible",
        SAFETY, "pinned-history", "removed a pinned segment", id="delete-pinned-segments",
    ),
    pytest.param(
        EPOCH,
        "remaining.is_some_and(|r| r.value.is_some())",
        "false // drop the tombstone even if an older put survives",
        SAFETY, "tombstone-shadow", "current disk view", id="drop-shadowing-tombstone",
    ),
    pytest.param(
        REFCOUNT,
        "                    self.close(reader);",
        """                    // Expire the reader, forgetting to release its file pins.
                    self.activity.remove(&(at, reader));
                    self.snapshots.remove(&reader);""",
        HEALING, "silent-reader", "obsolete disk space did not converge", id="expire-without-unpinning",
    ),
    pytest.param(
        EPOCH,
        "    fn compact(&self, world: &mut dyn World) {",
        """    fn compact(&self, world: &mut dyn World) {
        if !self.readers.is_empty() {
            return; // suspend all compaction, not just compaction of pinned files
        }""",
        USABILITY, "reader-does-not-block-gc", "obsolete disk space did not converge",
        id="global-gc-stoppage",
    ),
])
def test_policy_errors_are_counterexamples(tmp_path, source, before, after, gate, scenario, reason):
    code = source.read_text(encoding="utf-8")
    assert code.count(before) == 1, before
    candidate = tmp_path / "lib.rs"
    candidate.write_text(code.replace(before, after), encoding="utf-8")
    report = grade_design_kernel_task(TASK, candidate)
    _assert_failure(report)
    result = _assert_counterexample(report, gate, scenario, reason)
    assert report["counterexample"] == {**result["counterexample"], "gate": gate}, report
    assert report["error_message"] == result["failure"], report


def test_compile_error_is_invalid(tmp_path):
    candidate = tmp_path / "lib.rs"
    candidate.write_text("pub mod contract;\npub struct Compactor {\n", encoding="utf-8")
    report = grade_design_kernel_task(TASK, candidate)
    assert (report["verdict"], report["termination_reason"]) == ("INVALID", "COMPLETED"), report
    assert report["error_kind"] == "INVALID_CANDIDATE_INTERFACE", report
    assert "rustc failed" in report["error_message"], report
    assert "unclosed delimiter" in report["error_message"], report


def test_cli_grade_from_contestant_workspace(tmp_path):
    exported = _cli("export", "--task", TASK, "--out", tmp_path)
    workspace = Path(exported["export_dir"])
    (workspace / "src/lib.rs").write_bytes(REFCOUNT.read_bytes())
    out = tmp_path / "report.json"
    report = _cli("grade", "--task", TASK, "--candidate", workspace,
                  "--out", out, "--fail-on-non-pass")
    _assert_pass(report)
    assert json.loads(out.read_text(encoding="utf-8")) == report
