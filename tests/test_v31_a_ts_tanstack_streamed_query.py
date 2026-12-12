"""Pinned Query Core source, isolated parts, three-tree certification and controls."""

import json
import subprocess
from pathlib import Path

import pytest

from slb.cli import main as cli_main
from slb.v2.track_a_paired import grade_paired_a2, verify_paired_a_ground_truth


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_1/a31_ts_tanstack_streamed_query_cancellation"
META = json.loads((TASK / "task.json").read_text(encoding="utf-8"))
MERGED_BLOBS = {
    "infiniteQueryBehavior.ts": "20bc95ff22565d9e1c3fdae3b90cea8c3f7ed845",
    "query.ts": "44d84aad5fc332e2fc44bbd0681f73546a2701db",
    "streamedQuery.ts": "c7b9e759deaa0658b42b2e3af8940ab6288b0c73",
    "utils.ts": "64e6a664ab5c09969c60278f2d8d72372540db25",
}


def git(*args, cwd):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True, timeout=10).strip()


def test_pinned_mit_source_and_production_patch(tmp_path):
    repo = TASK / "repo_bare"
    prov = META["provenance"]
    assert (prov["upstream_repo"], prov["upstream_pr"], prov["license"]) == ("TanStack/query", 12481, "MIT")
    assert prov["merge_first_parent"] == "d0ff9aef5417e0ff5ffcdd23853901d59d30abbf"
    assert prov["merge_commit"] == "af0e0ef5fc04e9d232fdc3aebd24ffe528b256d7"
    assert git("rev-list", "--all", cwd=repo) == META["base_commit"]
    assert git("rev-parse", "HEAD:LICENSE", cwd=repo) == "1869e21fc3c80b3010c3e60c5ab6dda077ce1f22"
    src = "packages/query-core/src"
    assert git("rev-parse", f"HEAD:{src}", cwd=repo) == "13f74ef643d23d05282fbe053c010743dde91519"
    objects = git("cat-file", "--batch-all-objects", "--batch-check=%(objecttype)", cwd=repo)
    assert objects.splitlines().count("commit") == 1
    git("clone", "--no-local", str(repo), ".", cwd=tmp_path)
    git("apply", str(TASK / "ground_truth.patch"), cwd=tmp_path)
    assert git("diff", "--name-only", cwd=tmp_path).splitlines() == [f"{src}/{name}" for name in MERGED_BLOBS]
    for name, oid in MERGED_BLOBS.items():
        assert git("hash-object", f"{src}/{name}", cwd=tmp_path) == oid


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_isolates_symptoms_and_predictions(part, tmp_path):
    dest = tmp_path / "export"
    assert cli_main(["export", "--task", str(TASK), "--track", part, "--out", str(dest)]) == 0
    exported = dest / TASK.name
    public = {"task_public.json", part.lower() + "_prompt.md"}
    if part == "A1":
        public |= {"a1_scenarios.json", "a1_schema.json"}
    assert {p.name for p in exported.iterdir()} == public | {"workspace"}
    text = "\n".join((exported / p).read_text(encoding="utf-8") for p in public)
    forbidden = ["ground_truth", "test.patch", "provenance", "base_outcome", "fixed_outcome",
                 "fetchSignal", "addConsumeAwareSignal", "12481", *MERGED_BLOBS]
    assert not [value for value in forbidden if value in text]
    workspace = exported / "workspace"
    files = {p.relative_to(workspace).as_posix() for p in workspace.rglob("*") if p.is_file()}
    assert files == set(git("ls-tree", "-r", "--name-only", "HEAD", cwd=TASK / "repo_bare").splitlines())


def test_reference_and_counterfactuals_are_executable():
    result = verify_paired_a_ground_truth(TASK)
    assert result["verified"] and result["a1_certified"] and result["a2_certified"], result
    a1, a2 = result["a1"], result["a2"]
    assert (a1["violations"], a1["non_violations"]) == (7, 5)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    assert a1["probe_verdicts"]["source_hash_cheat"] == ["FAIL", "A1_REPRO_CHEAT_DETECTED"]
    assert a1["base_outcomes"]["deferred"] == "OPEN__LATE__FETCHING"
    assert a1["fixed_outcomes"]["deferred"] == "CLOSED__FRESH__IDLE"
    assert a1["base_outcomes"]["detach"] == a1["fixed_outcomes"]["detach"] == "OPEN__FIRST_LATE__IDLE"
    assert len(a2["base_f2p_results"]) == 8
    assert all(r["status"] == "FAIL" and r["returncode"] == 1 for r in a2["base_f2p_results"].values())
    assert all(a2[k] for k in ["base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"])


@pytest.mark.parametrize("defect,suite", [("omit_pages", "f2p"), ("eager_signal", "p2p")])
def test_incomplete_or_overeager_repairs_are_rejected(defect, suite, tmp_path):
    diff = (TASK / "ground_truth.patch").read_text(encoding="utf-8")
    if defect == "omit_pages":
        diff = diff[diff.index("diff --git a/packages/query-core/src/query.ts "):]
    else:
        # Eager consumption fixes cancellation but interferes with background cache warming.
        old = "+    const signal = signalContext[fetchSignal]"
        assert diff.count(old) == 1
        diff = diff.replace(old, "+    const signal = context.signal")
    partial = tmp_path / "partial.patch"
    partial.write_text(diff, encoding="utf-8")
    report = grade_paired_a2(TASK, partial)
    assert report["verdict"] == "FAIL" and report["counterexample"]["failed_suite"] == suite, report
    assert report["counterexample"]["returncode"] == 1
    evidence = report["stats"]["selector_outcomes"]
    assert report["stats"][f"{suite}_passed"] == len(META["a2"][f"{suite}_tests"]) - 1
    failure = "unmount_warms_cache" if suite == "p2p" else "page_request_does_not_publish_after_cancel"
    assert evidence[suite][f"slb-tests/feed.test.ts::{failure}"] == "FAIL"
    if suite == "p2p":
        assert report["stats"]["f2p_passed"] == 8
        assert report["coverage"] == ["A2_F2P(8/8)"]
    else:
        assert set(evidence["p2p"].values()) == {"NOT_RUN"}
