"""Paired Tokio benchmark: exports, executable reference and A1 negatives."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/a23_oss_tokio_waker_clone_vtable"
A1_FILES = {"a1_prompt.md", "a1_schema.json", "a1_scenarios.json"}


def cli(command: str, *args: str, expected_status: int = 0, timeout: int = 20) -> dict:
    result = subprocess.run(
        [sys.executable, "-m", "slb.cli", command, "--task", str(TASK), *args],
        cwd=ROOT, text=True, capture_output=True, timeout=timeout,
    )
    assert result.returncode == expected_status, result.stdout + result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_has_only_public_assets(tmp_path: Path, part: str) -> None:
    export = cli("export", "--track", part, "--out", str(tmp_path / part), timeout=90)
    dest = Path(export["export_dir"])
    assert dest == tmp_path / part / TASK.name
    public_assets = A1_FILES if part == "A1" else {"a2_prompt.md"}
    assert {path.name for path in dest.iterdir()} == public_assets | {"task_public.json", "workspace"}
    meta = json.loads((dest / "task_public.json").read_text())
    assert set(meta) == {
        "task_id", "track", "origin_date", "family", "tier", "quadrant", "task_format",
        "part", "base_commit", "language",
    }
    assert (meta["part"], meta["language"], meta["origin_date"], meta["quadrant"]) == (
        part, "rust", "2026-11-26", "system_tools_lang",
    )
    # Test the whole tree, not just top-level names in the exported package.
    workspace = dest / "workspace"
    paths = {path.name for path in workspace.rglob("*")}
    assert paths.isdisjoint({
        ".git", "repo_bare", "ground_truth.patch", "test.patch", "a1_runner.py", "a1_ground_truth.json",
        "slb_join_context_probe.rs", "slb_waker_clone_vtable.rs", "slb_observe.rs",
    })
    assert (workspace / "LICENSE").read_text().startswith("MIT License")
    assert (workspace / "vendor/pin-project-lite/src/lib.rs").is_file()
    source = (workspace / "tokio/src/task/join_set.rs").read_text()
    assert "slb_with_notified_context" not in source
    if part == "A1":
        schema = json.loads((dest / "a1_schema.json").read_text())
        assert "reconstructed_state_machine" in schema["required"]
    else:
        prompt = (dest / "a2_prompt.md").read_text()
        for public in ("Context::waker", "Waker::will_wake", "JoinSet", "block_on"):
            assert public in prompt
        for spoiler in (
            ".rs", "RawWaker", "WakerRef", "vtable", "ListEntry", "IdleNotifiedSet", "#8819",
        ):
            assert spoiler.casefold() not in prompt.casefold()


def test_verify_a_gt_executes_both_parts() -> None:
    result = cli("verify-a-gt", timeout=240)
    assert result["verified"] is True
    assert result["a1_certified"] is result["a2_certified"] is True
    a2 = result["a2"]
    meta = json.loads((TASK / "task.json").read_text())["a2"]
    assert set(a2["base_f2p_results"]) == set(meta["f2p_tests"])
    assert all(
        case["status"] == "FAIL"
        and case["returncode"] == 101
        and case["detail"] == "Verified 1 failed Rust test(s) out of 1 executed"
        for case in a2["base_f2p_results"].values()
    )
    assert a2["base_p2p_passed"] is a2["gt_f2p_passed"] is a2["gt_p2p_passed"] is True


def reference_submission() -> dict:
    truth = json.loads((TASK / "a1_ground_truth.json").read_text())
    sm = truth["state_machine"]
    return {
        "state_carriers": [aliases[0] for aliases in truth["state_carriers"].values()],
        "affected_entrypoints": [aliases[0] for aliases in truth["affected_entrypoints"].values()],
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        "reconstructed_state_machine": {
            "entity": sm["entity"], "states": sm["required_states"],
            "transitions": sm["required_transitions"], "broken_invariant": sm["broken_invariant"],
        },
    }


@pytest.mark.parametrize("mistake, verdict, kind", [
    ("missing_machine", "INVALID", "INVALID_A1_SUBMISSION"),
    ("wrong_transition", "FAIL", "A1_ABSTRACTION_MISMATCH"),
    ("optimistic_prediction", "FAIL", "A1_ABSTRACTION_MISMATCH"),
])
def test_rejects_incorrect_a1(tmp_path: Path, mistake: str, verdict: str, kind: str) -> None:
    submission = reference_submission()
    if mistake == "missing_machine":
        del submission["reconstructed_state_machine"]
    elif mistake == "wrong_transition":
        transitions = submission["reconstructed_state_machine"]["transitions"]
        edge = next(t for t in transitions if t["event"] == "compare_entry_context_to_clone")
        edge["status"] = "present_healthy"
    else:
        submission["scenario_predictions"]["waiter_refresh"] = {
            "observed_outcome": "RETAINED_ON_SECOND_POLL", "violates_contract": False,
        }
    candidate = tmp_path / "a1_submission.json"
    candidate.write_text(json.dumps(submission))
    result = cli("grade", "--track", "A1", "--candidate", str(candidate), "--fail-on-non-pass", expected_status=1)
    assert result["verdict"] == verdict
    assert result["error_kind"] == kind
    if mistake == "wrong_transition":
        assert result["counterexample"]["kind"] == "state_machine_mismatch"
    if mistake == "optimistic_prediction":
        assert result["counterexample"]["kind"] == "scenario_mismatch"
