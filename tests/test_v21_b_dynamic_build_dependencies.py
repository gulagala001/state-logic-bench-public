"""Verify candidate references and purposeful wrong designs through production Track B grading."""

import json
from pathlib import Path

import pytest

from slb.cli import main as cli_main
from slb.snapshot import compute_task_content_sha256
from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


ROOT = Path(__file__).resolve().parents[1]
TASK_ID = "b21_dynamic_build_dependencies"
TASK = ROOT / "examples" / "tasks_v2_1" / TASK_ID
REFERENCES = TASK / "references"
DEPTH_FIRST = REFERENCES / "reference_depth_first.py"
TOPOLOGICAL = REFERENCES / "reference_topological.py"
BASELINE_HOOK = "        return discovered\n"


@pytest.mark.parametrize("reference", [DEPTH_FIRST, TOPOLOGICAL], ids=lambda path: path.stem)
def test_candidate_reference_passes_production_grade(reference):
    report = grade_design_kernel_task(TASK, reference)
    assert report["verdict"] == "PASS", report
    assert report["termination_reason"] == "COMPLETED"
    assert report["official_eligible"] is False
    assert report["score"] == 1
    gates = report["stats"]["gates"]
    assert set(gates) == {
        "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
    }
    assert all(
        g["passed"] and g["checks_run"] > 0 and g["counterexample"] is None for g in gates.values()
    )
    assert gates["gate4_fuzz_interleaving"]["checks_run"] >= 128


@pytest.mark.parametrize(
    ("generated_method_body", "failed_gate", "scenario", "concern"),
    [
        pytest.param(
            "        return ()  # Static-only build: no generated prerequisites.\n",
            "gate1_safety",
            "cold-and-transitive",
            "cold build follows discovered producers: result does not match a clean build",
            id="static-only-misses-generated-producer",
        ),
        pytest.param(
            "        if not hasattr(self, 'known_dependencies'):\n"
            "            self.known_dependencies = {}\n"
            "        kept = self.known_dependencies.setdefault(target, set())\n"
            "        kept.update(discovered)\n"
            "        return tuple(sorted(kept))\n",
            "gate2_usability",
            "replace-active-requirement",
            "edit to dropped dependency must not trigger any compile: expected physical compile targets []",
            id="append-only-discovery-retains-obsolete-predecessor",
        ),
    ],
)
def test_wrong_designs_fail_for_the_intended_observable_reason(
    tmp_path, generated_method_body, failed_gate, scenario, concern,
):
    code = DEPTH_FIRST.read_text(encoding="utf-8")
    assert code.count(BASELINE_HOOK) == 1
    variant = tmp_path / "solution.py"
    variant.write_text(code.replace(BASELINE_HOOK, generated_method_body, 1), encoding="utf-8")
    report = grade_design_kernel_task(TASK, variant)
    assert report["verdict"] == "FAIL", report
    assert report["termination_reason"] == "COUNTEREXAMPLE_FOUND"
    gates = report["stats"]["gates"]
    gate = gates[failed_gate]
    assert not gate["passed"] and gate["counterexample"]["scenario"] == scenario
    assert concern in gate["failure"]
    if failed_gate == "gate2_usability":
        assert gates["gate1_safety"]["passed"]
        offending_calls = gate["counterexample"]["trace"][-1]["compiled"]
        # The new parser bytes are actually correct; unnecessary work alone
        # disqualifies this candidate. The final bundle need not recompile.
        assert set(offending_calls) == {"old", "parser"}


@pytest.mark.parametrize(
    ("original", "replacement", "message"),
    [
        pytest.param(
            "sorted(set(inputs.source_paths))",
            "dict.fromkeys(inputs.source_paths)",
            "reordered scan inputs are not an input edit: expected physical compile targets []",
            id="scan-order-is-not-an-edit",
        ),
        pytest.param(
            "sorted(set(inputs.source_paths))",
            "sorted(set(inputs.source_paths), reverse=True)[:1]",
            "edit to the other direct source invalidates only its target: "
            "result does not match a clean build",
            id="all-source-bytes-affect-output",
        ),
    ],
)
def test_scan_semantics_are_enforced(tmp_path, original, replacement, message):
    source = DEPTH_FIRST.read_text(encoding="utf-8")
    assert source.count(original) == 1
    variant = tmp_path / "solution.py"
    variant.write_text(source.replace(original, replacement, 1), encoding="utf-8")
    report = grade_design_kernel_task(TASK, variant)
    assert report["verdict"] == "FAIL", report
    assert report["termination_reason"] == "COUNTEREXAMPLE_FOUND"
    assert message in report["error_message"]
    assert report["counterexample"]["gate"] == "gate1_safety"


def test_cli_regrade_preserves_canonical_report_fields_and_task_digest(tmp_path, capsys):
    before = compute_task_content_sha256(TASK)
    candidate_bytes = DEPTH_FIRST.read_bytes()
    metadata = json.loads((TASK / "task.json").read_text(encoding="utf-8"))
    reports = []
    for index in range(2):
        out = tmp_path / f"report-{index}.json"
        assert cli_main([
            "grade", "--task", str(TASK), "--candidate", str(DEPTH_FIRST),
            "--out", str(out), "--fail-on-non-pass",
        ]) == 0
        capsys.readouterr()
        reports.append(json.loads(out.read_text(encoding="utf-8")))
    for report in reports:
        assert report["content_sha256"] == before
        for field in ("task_id", "task_format", "track", "origin_date", "family", "tier", "quadrant"):
            assert report[field] == metadata[field]
        assert (report["verdict"], report["termination_reason"]) == ("PASS", "COMPLETED")
        assert report["isolation_mode"] == "trusted_local_subprocess"
        assert report["official_eligible"] is report["policy_overridden"] is False
        del report["stats"]["elapsed_seconds"]
    assert reports[0] == reports[1]
    assert compute_task_content_sha256(TASK) == before
    assert DEPTH_FIRST.read_bytes() == candidate_bytes


def test_public_export_contains_no_answer_or_candidate_verifier(tmp_path):
    manifest = export_design_kernel_task(TASK, tmp_path)
    exported = Path(manifest["export_dir"])
    assert {file.name for file in exported.iterdir()} == {
        "task_public.json", "prompt.md", "contract.py", "solution.py",
    }
    public = json.loads((exported / "task_public.json").read_text(encoding="utf-8"))
    assert public["origin_date"] == "2026-03-16"
    assert "design_kernel_spec" not in public
    for file in exported.iterdir():
        data = file.read_text(encoding="utf-8")
        assert all(word not in data for word in ("#2743", "gate2_usability", "reference_depth_first"))
    assert (ROOT / "examples" / "tasks_v2_1" / TASK_ID).is_dir()
