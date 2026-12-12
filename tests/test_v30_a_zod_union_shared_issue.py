"""Offline acceptance checks for the paired Zod union task (native Node 24)."""

import hashlib
import json
import stat
import subprocess
from pathlib import Path

import pytest

from slb.cli import main as cli_main
from slb.sandbox import SandboxConfig
from slb.scoring import _validate_report
from slb.track_a.a2_grader import extract_patch_touched_paths
from slb.v2.track_a_paired import grade_paired_a1


TASK_ID = "a30_oss_zod_union_shared_issue_coalesce"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v3_0" / TASK_ID
FROZEN = "68792ce2d57adc0b726a4d7f230bc40ab55ce44b"
FIRST_PARENT = "5c2b41f2d6f0f5b1fed1bfd66165b74580d60b82"
MERGE = "43f0ef43ff7ce8042f02ed92f21a6420ebe47aaa"
SOURCE_TREE = "33c679064dd04a9290d1765a03e9a30fafe6328f"
SOURCE = "packages/zod/src/v4/core/schemas.ts"
MERGED_BLOB = "f02b98d213f19e7dd379321afddfbf5cf0a15cda"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def bare_git(*args):
    return subprocess.check_output(["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=15)


def blob_oid(content):
    return hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()


@pytest.fixture(scope="module")
def meta():
    return read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def node24():
    version = subprocess.check_output(["node", "--version"], text=True, timeout=5).strip()
    assert version.startswith("v24."), f"Native Node 24 required, found {version}"


def test_freeze_is_first_parent_source_with_the_actual_upstream_fix(meta, tmp_path):
    prov = meta["provenance"]
    assert (prov["upstream_repo"], prov["upstream_pr"], prov["license"]) == ("colinhacks/zod", 6772, "MIT")
    assert (prov["merge_first_parent"], prov["merge_commit"]) == (FIRST_PARENT, MERGE)
    assert meta["base_commit"] == FROZEN == bare_git("rev-parse", "HEAD").decode().strip()
    assert bare_git("rev-parse", f"{FROZEN}:packages/zod/src").decode().strip() == SOURCE_TREE
    # The packaged root is NOT the upstream merge and must not carry its history.
    commits = bare_git("cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)")
    assert [s for s in commits.decode().splitlines() if s.startswith("commit ")] == [f"commit {FROZEN}"]

    path = tmp_path / SOURCE
    path.parent.mkdir(parents=True)
    path.write_bytes(bare_git("show", f"{FROZEN}:{SOURCE}"))
    subprocess.run(
        ["git", "apply", "--no-index", str(TASK / meta["a2"]["ground_truth_patch_path"])],
        cwd=tmp_path, check=True, timeout=10,
    )
    assert blob_oid(path.read_bytes()) == MERGED_BLOB

    a2 = meta["a2"]
    hidden = "slb-tests/zod-union-shared-issue.test.ts"
    test_patch = (TASK / a2["test_patch_path"]).read_text(encoding="utf-8")
    assert extract_patch_touched_paths(test_patch) == (None, (hidden,))
    for group in ("f2p_tests", "p2p_tests"):
        assert len(set(a2[group])) >= 4
        assert {s.split("::")[0] for s in a2[group]} == {hidden}


def assert_exact_workspace(workspace):
    # Compare directories as well: even an empty .git/ is not a valid export.
    entries = {}
    for row in bare_git("ls-tree", "-rtz", FROZEN).split(b"\0"):
        if row:
            info, path = row.split(b"\t", 1)
            mode, _, oid = info.decode("ascii").split()
            entries[path.decode()] = (mode, oid)
    assert workspace.is_dir() and not workspace.is_symlink()
    paths = {p.relative_to(workspace).as_posix(): p for p in workspace.rglob("*")}
    assert paths.keys() == entries.keys()
    for rel, path in paths.items():
        mode, oid = entries[rel]
        actual_mode = path.lstat().st_mode
        if mode == "040000":
            assert stat.S_ISDIR(actual_mode), rel
        else:
            assert stat.S_ISREG(actual_mode), rel
            assert mode == ("100755" if actual_mode & stat.S_IXUSR else "100644"), rel
            assert blob_oid(path.read_bytes()) == oid, rel


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_cli_export_only_public_part_and_exact_frozen_workspace(meta, part, tmp_path, capsys):
    dest = tmp_path / "export"
    assert cli_main(["export", "--task", str(TASK), "--track", part, "--out", str(dest)]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert {p.name for p in dest.iterdir()} == {TASK_ID}
    out = dest / TASK_ID
    prompt = f"{part.lower()}_prompt.md"
    public = {prompt, "task_public.json"}
    metadata = {
        **{k: meta[k] for k in ("task_format", "task_id", "origin_date", "family", "tier", "quadrant", "language")},
        "base_commit": FROZEN, "part": part, "track": part,
    }
    a1, a2 = meta["a1"], meta["a2"]
    if part == "A1":
        public |= {"a1_schema.json", "a1_scenarios.json"}
        metadata.update(a1_mode="exec_repro", **{k: a1[k] for k in (
            "repro_target_path", "repro_test_selector", "repro_test_command",
        )})
    assert {p.name for p in out.iterdir()} == public | {"workspace"}
    assert not out.is_symlink() and all(not (out / p).is_symlink() for p in public)
    assert manifest == {**metadata, "export_dir": str(out.resolve())}
    assert read_json(out / "task_public.json") == metadata
    assert (out / prompt).read_bytes() == (TASK / prompt).read_bytes()

    if part == "A1":
        scenarios = read_json(out / "a1_scenarios.json")
        schema = read_json(out / "a1_schema.json")
        assert scenarios == read_json(TASK / a1["scenarios_path"])
        assert schema == read_json(TASK / a1["schema_path"])
        assert set(scenarios) == {"scenarios", "outcome_tokens"}
        assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
        assert set(schema["required"]) == {"scenario_predictions", "repro_test"}
        assert schema["properties"]["repro_test"]["properties"]["path"] == {"const": a1["repro_target_path"]}
    forbidden = {
        "provenance", "repo_bare", "base_outcome", "fixed_outcome", "reference_repro_path",
        a1["reference_repro_path"], a1["runner_path"], a1["ground_truth_path"],
        a2["test_patch_path"], a2["ground_truth_patch_path"], meta["provenance"]["upstream_url"],
        FIRST_PARENT, MERGE, SOURCE, "pushUnionIssues", "sameIssue",
        *(s.split("::")[0] for s in a2["f2p_tests"] + a2["p2p_tests"]),
    }
    if part == "A2":
        forbidden |= {"a1_scenarios", "repro_test", a1["repro_target_path"], a1["repro_test_selector"]}
    for name in public:
        text = (out / name).read_text(encoding="utf-8").casefold()
        assert not [s for s in forbidden if s.casefold() in text], name
    assert_exact_workspace(out / "workspace")


def test_cli_verify_a_gt_certifies_both_parts_and_rejects_bad_reproducers(meta, node24, capsys):
    rc = cli_main(["verify-a-gt", "--task", str(TASK)])
    cert = json.loads(capsys.readouterr().out)
    assert rc == 0 and cert["verified"] is True, cert
    assert cert["a1_certified"] and cert["a2_certified"]
    a1 = cert["a1"]
    assert (a1["a1_mode"], a1["reference_verdict"], a1["optimistic_verdict"]) == ("exec_repro", "PASS", "FAIL")
    truth = read_json(TASK / meta["a1"]["ground_truth_path"])["scenarios"]
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {k: row[f"{version}_outcome"] for k, row in truth.items()}
    assert a1["violations"] >= 3 and a1["non_violations"] >= 3
    assert a1["probe_verdicts"] == {
        "source_hash_cheat": ["FAIL", "A1_REPRO_CHEAT_DETECTED"],
        "always_pass": ["FAIL", "A1_REPRO_PASSED_ON_BASE"],
        "always_fail": ["FAIL", "A1_REPRO_FAILED_ON_FIXED"],
        "syntax_broken": ["INVALID", "INVALID_A1_REPRO_TEST"],
    }
    a2 = cert["a2"]
    assert all(a2[k] for k in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"))
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(meta["a2"]["f2p_tests"])
    assert all((r["status"], r["returncode"]) == ("FAIL", 1) for r in a2["base_f2p_results"].values())


def test_grade_paired_a1_validates_three_tree_evidence_for_scoring(meta, node24, tmp_path):
    cfg = meta["a1"]
    truth = read_json(TASK / cfg["ground_truth_path"])["scenarios"]
    submission = {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth.items()
        },
        "repro_test": {
            "path": cfg["repro_target_path"],
            "content": (TASK / cfg["reference_repro_path"]).read_text(encoding="utf-8"),
        },
    }
    candidate = tmp_path / "submission.json"
    candidate.write_text(json.dumps(submission), encoding="utf-8")
    report = grade_paired_a1(TASK, candidate, sandbox=SandboxConfig(mode="local"))
    assert report["verdict"] == "PASS", report
    assert report["a1_mode"] == "exec_repro" and report["official_eligible"] is False
    evidence = report["repro_breakdown"]
    for tree, expected in (("base", ("FAIL", 1)), ("fixed", ("PASS", 0)), ("neutral", ("FAIL", 1))):
        assert (evidence[f"{tree}_status"], evidence[f"{tree}_returncode"]) == expected
    assert evidence["neutral_mutated_files"] == [SOURCE]
    _validate_report(report, 0)
