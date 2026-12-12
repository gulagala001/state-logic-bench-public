"""Offline paired-task acceptance for nats.go PR 2298 (native Go client only)."""

import hashlib
import json
import stat
import subprocess
from pathlib import Path

import pytest

from slb.cli import main
from slb.sandbox import SandboxConfig
from slb.scoring import _validate_report
from slb.track_a.a2_grader import extract_patch_touched_paths
from slb.v2.track_a_paired import grade_paired_a1, verify_paired_a_ground_truth


TASK_ID = "a30_oss_nats_go_async_pub_republish_deadlock"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v3_0" / TASK_ID
FROZEN = "71f86c956a512b90434d9c19a6bc3435b163e1dd"
BASE = "1be92d7e464b04eef42b6e2531c7b21020a1a402"
BASE_TREE = "132d0bf70779623f03f209ea59cb2be5c22ceecb"
PR_HEAD = "12855fc7f576e94fa3b7870d28d0d93c6f321196"
FIRST_PARENT = "5e640dd9c4bc0df34dc162e4a6d3962d3ece8f78"
MERGE = "4e7947ae1a2cef472bba78bcdd96d3a85fccd668"
# Expected production blobs from PR_HEAD, i.e. the repair applied to BASE.
# FIRST_PARENT has a separate js.go change: MERGE:js.go is *not* this blob.
REPAIRED = {
    "js.go": "030e4672562e7d7488c428b0fcfde327d24f98d1",
    "jetstream/publish.go": "93001ba48329d416fd155f732b2d353ee56aadf9",
}


def read_json(path):
    return json.loads(path.read_bytes())


def frozen_git(*args):
    return subprocess.check_output(["git", "--git-dir", str(TASK / "repo_bare"), *args], timeout=15)


def oid(kind, data):
    return hashlib.sha1(f"{kind} {len(data)}\0".encode() + data).hexdigest()


@pytest.fixture(scope="module")
def meta():
    return read_json(TASK / "task.json")


def test_snapshot_and_pr_production_delta(meta, tmp_path):
    prov = meta["provenance"]
    assert (prov["upstream_repo"], prov["upstream_pr"], prov["license"]) == ("nats-io/nats.go", 2298, "Apache-2.0")
    assert (prov["base_commit"], prov["pr_head_commit"], prov["merge_first_parent"], prov["merge_commit"]) == (
        BASE, PR_HEAD, FIRST_PARENT, MERGE,
    )
    assert set(prov["production_files"]) == REPAIRED.keys()
    assert meta["base_commit"] == FROZEN == frozen_git("rev-list", "--parents", "HEAD").decode().strip()
    # No unreachable objects carrying upstream history, tests, or the solution.
    assert set(frozen_git("cat-file", "--batch-all-objects", "--batch-check=%(objectname)").splitlines()) == set(
        frozen_git("rev-list", "--objects", "--no-object-names", FROZEN).splitlines()
    )
    # Remove just the raw root tree entry for vendor. This verifies *all* other
    # names, modes and contents without writing an index or objects into repo_bare.
    tree = frozen_git("cat-file", "tree", FROZEN + "^{tree}")
    vendor = b"40000 vendor\0" + bytes.fromhex(frozen_git("rev-parse", FROZEN + ":vendor").decode().strip())
    assert tree.count(vendor) == 1 and oid("tree", tree.replace(vendor, b"")) == BASE_TREE
    modules = frozen_git("show", FROZEN + ":vendor/modules.txt").decode().splitlines()
    assert {line.split()[1] for line in modules if line.startswith("# ")} == {
        "github.com/klauspost/compress", "github.com/nats-io/nkeys", "github.com/nats-io/nuid",
        "golang.org/x/crypto", "golang.org/x/sys",
    }

    patch = TASK / meta["a2"]["ground_truth_patch_path"]
    err, paths = extract_patch_touched_paths(patch.read_text())
    assert err is None and set(paths) == REPAIRED.keys()
    for path in paths:
        dest = tmp_path / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(frozen_git("show", f"{FROZEN}:{path}"))
    subprocess.run(["git", "apply", "--no-index", str(patch)], cwd=tmp_path, check=True, timeout=10)
    assert {p: oid("blob", (tmp_path / p).read_bytes()) for p in paths} == REPAIRED


def test_offline_go_evidence_is_injected_not_shipped(meta):
    a1, a2 = meta["a1"], meta["a2"]
    assert meta["language"] == "go"
    for cmd in (a1["repro_test_command"], a2["test_command"]):
        assert cmd[:2] == ["go", "test"] and "-mod=vendor" in cmd
        assert any(arg.startswith("-timeout=") for arg in cmd)
        assert not any("-modfile" in arg for arg in cmd)
    f2p, p2p = (set(a2[k]) for k in ("f2p_tests", "p2p_tests"))
    assert len(f2p) >= 2 and len(p2p) >= 2 and not f2p & p2p
    hidden = {selector.split("::")[0] for selector in f2p | p2p}
    err, paths = extract_patch_touched_paths((TASK / a2["test_patch_path"]).read_text())
    assert err is None and hidden <= set(paths) and not REPAIRED.keys() & set(paths)
    assert all(path.endswith("_test.go") for path in hidden)
    base_files = set(frozen_git("ls-tree", "-r", "--name-only", FROZEN).decode().splitlines())
    assert not (set(paths) | {a1["repro_target_path"]}) & base_files


def check_workspace(workspace):
    assert workspace.is_dir() and not workspace.is_symlink()
    actual = {p.relative_to(workspace).as_posix(): p for p in workspace.rglob("*")}
    expected = {}
    for entry in frozen_git("ls-tree", "-rtz", FROZEN).split(b"\0")[:-1]:
        header, name = entry.split(b"\t", 1)
        mode, _, sha = header.decode().split()
        expected[name.decode()] = (mode, sha)
    assert actual.keys() == expected.keys()  # including empty dirs and dotfiles
    for name, (mode, sha) in expected.items():
        path = actual[name]
        perms = path.lstat().st_mode
        if mode == "040000":
            assert stat.S_ISDIR(perms), name
        else:
            assert stat.S_ISREG(perms), name
            assert mode == ("100755" if perms & stat.S_IXUSR else "100644"), name
            assert oid("blob", path.read_bytes()) == sha, name


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_is_exact_public_part(meta, part, tmp_path, capsys):
    dest = tmp_path / "out"
    assert main(["export", "--task", str(TASK), "--track", part, "--out", str(dest)]) == 0
    out = dest / TASK_ID
    assert list(dest.iterdir()) == [out] and not out.is_symlink()
    prompt = f"{part.lower()}_prompt.md"
    files = {prompt, "task_public.json"}
    public = {k: meta[k] for k in ("task_id", "family", "tier", "quadrant", "origin_date", "task_format", "language")}
    public.update(track=part, part=part, base_commit=FROZEN)
    a1, a2 = meta["a1"], meta["a2"]
    if part == "A1":
        files.update(("a1_schema.json", "a1_scenarios.json"))
        public["a1_mode"] = "exec_repro"
        public.update({k: a1[k] for k in ("repro_target_path", "repro_test_command", "repro_test_selector")})
    assert {p.name for p in out.iterdir()} == files | {"workspace"}
    assert all(stat.S_ISREG((out / f).lstat().st_mode) for f in files)
    assert json.loads(capsys.readouterr().out) == dict(public, export_dir=str(out.resolve()))
    assert read_json(out / "task_public.json") == public
    assert (out / prompt).read_bytes() == (TASK / meta[part.lower()]["prompt_path"]).read_bytes()
    if part == "A1":
        scenarios = read_json(out / "a1_scenarios.json")
        assert scenarios == read_json(TASK / a1["scenarios_path"])
        assert scenarios.keys() == {"scenarios", "outcome_tokens"}
        assert all(row.keys() == {"id", "description"} for row in scenarios["scenarios"])
        schema = read_json(out / "a1_schema.json")
        assert schema == read_json(TASK / a1["schema_path"])
        assert set(schema["required"]) == {"scenario_predictions", "repro_test"}
        assert schema["properties"]["repro_test"]["properties"]["path"] == {"const": a1["repro_target_path"]}
    private = {
        BASE, FIRST_PARENT, PR_HEAD, MERGE, meta["provenance"]["upstream_url"], "repo_bare", "provenance",
        "base_outcome", "fixed_outcome", a1["ground_truth_path"], a1["reference_repro_path"], a1["runner_path"],
        a2["ground_truth_patch_path"], a2["test_patch_path"], *REPAIRED, "handleAsyncErrAndUnlock",
    }
    for sel in [*a2["f2p_tests"], *a2["p2p_tests"]]:
        private.update(sel.split("::"))
    if part == "A2":
        private.update(("a1_scenarios", "repro_test", a1["repro_target_path"], a1["repro_test_selector"].split("::")[-1]))
    for filename in files:
        text = (out / filename).read_text().casefold()
        assert not [s for s in private if s.casefold() in text], filename
    check_workspace(out / "workspace")


def test_native_gt_certification(meta):
    cert = verify_paired_a_ground_truth(TASK, a2_sandbox=SandboxConfig(mode="local"))
    assert cert["verified"] and cert["a1_certified"] and cert["a2_certified"], cert
    assert (cert["task_id"], cert["base_commit"]) == (TASK_ID, FROZEN)
    a1, a2 = cert["a1"], cert["a2"]
    truth = read_json(TASK / meta["a1"]["ground_truth_path"])["scenarios"]
    for side in ("base", "fixed"):
        assert a1[f"{side}_outcomes"] == {k: v[f"{side}_outcome"] for k, v in truth.items()}
    assert a1["violations"] >= 3 and a1["non_violations"] >= 3
    assert (a1["a1_mode"], a1["reference_verdict"], a1["optimistic_verdict"]) == ("exec_repro", "PASS", "FAIL")
    assert a1["probe_verdicts"] == {
        "always_pass": ["FAIL", "A1_REPRO_PASSED_ON_BASE"],
        "always_fail": ["FAIL", "A1_REPRO_FAILED_ON_FIXED"],
        "syntax_broken": ["INVALID", "INVALID_A1_REPRO_TEST"],
        "source_hash_cheat": ["FAIL", "A1_REPRO_CHEAT_DETECTED"],
    }
    assert all(a2[k] for k in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"))
    assert a2["fixed_verdict"] == "PASS"
    regressions = a2["base_f2p_results"]
    assert regressions.keys() == set(meta["a2"]["f2p_tests"])
    assert all((r["status"], r["returncode"]) == ("FAIL", 1) for r in regressions.values()), regressions


def test_a1_reference_scores_with_three_executed_trees(meta, tmp_path):
    cfg = meta["a1"]
    truth = read_json(TASK / cfg["ground_truth_path"])["scenarios"]
    ref = {
        "scenario_predictions": {
            sid: {"observed_outcome": v["base_outcome"], "violates_contract": v["violates_contract"]}
            for sid, v in truth.items()
        },
        "repro_test": {"path": cfg["repro_target_path"], "content": (TASK / cfg["reference_repro_path"]).read_text()},
    }
    sub = tmp_path / "attempt.json"
    sub.write_text(json.dumps(ref))
    rep = grade_paired_a1(TASK, sub, sandbox=SandboxConfig(mode="local"))
    assert rep["verdict"] == "PASS", rep
    assert rep["official_eligible"] is False and rep["a1_mode"] == "exec_repro"
    evidence = rep["repro_breakdown"]
    assert set(evidence["neutral_mutated_files"]) == REPAIRED.keys()
    for side, exp in {"base": ("FAIL", 1), "fixed": ("PASS", 0), "neutral": ("FAIL", 1)}.items():
        assert (evidence[side + "_status"], evidence[side + "_returncode"]) == exp
    _validate_report(rep, 0)
