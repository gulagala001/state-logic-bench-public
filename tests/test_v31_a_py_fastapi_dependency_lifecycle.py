"""Offline evidence for the FastAPI dependency lifecycle task (upstream #16739)."""
import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from slb.v2.track_a_paired import (
    export_paired_a_task,
    grade_paired_a2,
    load_paired_a_task,
    verify_paired_a_ground_truth,
)

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_1/a31_py_fastapi_dependency_lifecycle"
BASE = "95303dcb936e2c02a5c93931b8aa12f398ba43be"
UPSTREAM = "7030191986461b9e5192d29489a05f15f7f79707"
MERGE = "5f4f9c197654e22c39456bd9c3928069d54c0c41"
FIXED = {
    "fastapi/concurrency.py": "20169c53e8775a5f449a25e01f70841891ddca4d",
    "fastapi/dependencies/utils.py": "339729d0633a9d90fc06089e74896082c6ce7a85",
}


def test_source_and_production_fix(tmp_path):
    bundle = load_paired_a_task(TASK)
    source = bundle.provenance
    assert (source["upstream_repo"], source["upstream_pr"]) == ("fastapi/fastapi", 16739)
    assert (source["merge_first_parent"], source["merge_commit"]) == (UPSTREAM, MERGE)
    assert bundle.origin_date == source["merged_at"][:10] == "2026-11-13"
    assert bundle.base_commit == BASE

    def git(*args):
        return subprocess.check_output(["git", f"--git-dir={bundle.repo_bare_path}", *args],
                                       timeout=15).decode().strip()

    assert git("rev-list", "--parents", "--all") == BASE
    assert git("rev-parse", "HEAD^{tree}") == "949d624f2771422bd940d1d8940e6c706f165556"
    assert git("rev-parse", "HEAD:fastapi") == source["production_tree"]
    assert git("rev-parse", "HEAD:LICENSE") == "3e92463e6bd522a2a21e5f0a80d8089d6c4be20d"
    assert "MIT License" in git("show", "HEAD:LICENSE")
    export_paired_a_task(TASK, tmp_path, part="A2")
    workspace = tmp_path / "workspace"
    subprocess.run(["git", "apply", "--no-index", bundle.a2.ground_truth_patch_path],
                   cwd=workspace, timeout=10, check=True)
    for path, oid in FIXED.items():
        data = (workspace / path).read_bytes()
        assert hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() == oid


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_clean_independent_workspaces(tmp_path, part):
    export_paired_a_task(TASK, tmp_path, part=part)
    public = {part.lower() + "_prompt.md", "task_public.json"}
    if part == "A1":
        public |= {"a1_schema.json", "a1_scenarios.json"}
    assert {p.name for p in tmp_path.iterdir()} == public | {"workspace"}
    workspace = tmp_path / "workspace"
    assert {p.name for p in workspace.iterdir()} == {"fastapi", "LICENSE", "README.md"}
    assert not list(workspace.rglob(".agents"))
    for filename in public:
        text = (tmp_path / filename).read_text()
        for marker in (UPSTREAM, MERGE, "16739", "base_outcome", "fixed_outcome",
                       "fastapi/concurrency.py", "fastapi/dependencies/utils.py",
                       "_solve_generator", "_asynccontextmanager_with_shielded_exit"):
            assert marker not in text


def test_scenarios_three_tree_reproducer_and_repair():
    cert = verify_paired_a_ground_truth(TASK)
    assert cert["verified"] and cert["a1_certified"] and cert["a2_certified"], cert
    a1, a2 = cert["a1"], cert["a2"]
    assert a1["a1_mode"] == "exec_repro"
    assert (a1["violations"], a1["non_violations"]) == (6, 6)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    truth = json.loads((TASK / "a1_ground_truth.json").read_text())["scenarios"]
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {k: v[f"{version}_outcome"] for k, v in truth.items()}
    assert a1["probe_verdicts"]["source_hash_cheat"] == ["FAIL", "A1_REPRO_CHEAT_DETECTED"]
    assert len(a2["base_f2p_results"]) == 6
    assert all((case["status"], case["returncode"]) == ("FAIL", 1)
               for case in a2["base_f2p_results"].values())
    assert all(a2[key] for key in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"))
    assert a2["fixed_verdict"] == "PASS"


def test_http_only_fix_is_not_a_complete_repair(tmp_path):
    patch = (TASK / "ground_truth.patch").read_text()
    line = "cm = _asynccontextmanager_with_shielded_exit(cm, cleanup_scope)"
    assert patch.count(line) == 1
    candidate = tmp_path / "http-only.patch"
    candidate.write_text(patch.replace(line, "cm = cm if isinstance(request, WebSocket) else " + line[5:]))
    report = grade_paired_a2(TASK, candidate)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", "A2_F2P_FAIL"), report
    assert "test_websocket_preflight_unwinds_prior_loan" in report["counterexample"]["stdout_tail"]
    assert report["stats"]["f2p_passed"] == 5 and not report["coverage"]
    evidence = report["stats"]["selector_outcomes"]
    assert evidence["f2p"]["tests/test_lifetime.py::test_websocket_preflight_unwinds_prior_loan"] == "FAIL"
    assert set(evidence["p2p"].values()) == {"NOT_RUN"}
