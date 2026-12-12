"""Offline acceptance checks for the paired hyper HTTP/1.1 100-Continue write-order task."""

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


TASK_ID = "a30_oss_hyper_h1_continue_write_order"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v3_0" / TASK_ID
FROZEN = "cb16b6c13864177a89c1ca42da4f0f0e03f95ca9"
UPSTREAM_BASE = "71325101031883ddb4f338041458fc6877161ea7"
UPSTREAM_MERGE = "84e063d63ff9e5c3a3dcaf37dec9b2901a487416"
PROD_FILES = ("src/proto/h1/conn.rs", "src/proto/h1/encode.rs")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def bare_git(*args: str) -> bytes:
    return subprocess.check_output(["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=15)


def blob_oid(content: bytes) -> str:
    return hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()


@pytest.fixture(scope="module")
def meta():
    return read_json(TASK / "task.json")


def test_freeze_is_single_commit_and_gt_patch_touches_only_prod_files(meta, tmp_path):
    prov = meta["provenance"]
    assert (prov["upstream_repo"], prov["upstream_pr"], prov["license"]) == ("hyperium/hyper", 4300, "MIT")
    assert (prov["base_commit"], prov["merge_commit"]) == (UPSTREAM_BASE, UPSTREAM_MERGE)
    assert meta["base_commit"] == FROZEN == bare_git("rev-parse", "HEAD").decode().strip()

    commits = bare_git("cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)")
    assert [s for s in commits.decode().splitlines() if s.startswith("commit ")] == [f"commit {FROZEN}"]

    gt_patch = (TASK / meta["a2"]["ground_truth_patch_path"]).read_text(encoding="utf-8")
    assert set(extract_patch_touched_paths(gt_patch)[1]) == set(PROD_FILES)

    for rel in PROD_FILES:
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(bare_git("show", f"{FROZEN}:{rel}"))
    subprocess.run(
        ["git", "apply", "--no-index", str(TASK / meta["a2"]["ground_truth_patch_path"])],
        cwd=tmp_path,
        check=True,
        timeout=10,
    )

    a2 = meta["a2"]
    hidden = "tests/slb_h1_continue_write_order.rs"
    test_patch = (TASK / a2["test_patch_path"]).read_text(encoding="utf-8")
    assert extract_patch_touched_paths(test_patch) == (None, (hidden,))
    for group in ("f2p_tests", "p2p_tests"):
        assert len(set(a2[group])) >= 3
        assert {s.split("::")[0] for s in a2[group]} == {hidden}


def assert_exact_workspace(workspace: Path):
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
def test_cli_export_only_public_part_and_leak_free(meta, part, tmp_path, capsys):
    dest = tmp_path / "export"
    assert cli_main(["export", "--task", str(TASK), "--track", part, "--out", str(dest)]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert {p.name for p in dest.iterdir()} == {TASK_ID}
    out = dest / TASK_ID
    prompt = f"{part.lower()}_prompt.md"
    public = {prompt, "task_public.json"}
    metadata = {
        **{k: meta[k] for k in ("task_format", "task_id", "origin_date", "family", "tier", "quadrant", "language")},
        "base_commit": FROZEN,
        "part": part,
        "track": part,
    }
    a1, a2 = meta["a1"], meta["a2"]
    if part == "A1":
        public |= {"a1_schema.json", "a1_scenarios.json"}
        metadata.update(
            a1_mode="exec_repro",
            **{k: a1[k] for k in ("repro_target_path", "repro_test_selector", "repro_test_command")},
        )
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
        "provenance",
        "repo_bare",
        "base_outcome",
        "fixed_outcome",
        "reference_repro_path",
        a1["reference_repro_path"],
        a1["runner_path"],
        a1["ground_truth_path"],
        a2["test_patch_path"],
        a2["ground_truth_patch_path"],
        meta["provenance"]["upstream_url"],
        UPSTREAM_BASE,
        UPSTREAM_MERGE,
        *PROD_FILES,
        "buffer_chunk",
        "write_continue",
        *(s.split("::")[0] for s in a2["f2p_tests"] + a2["p2p_tests"]),
    }
    if part == "A2":
        forbidden |= {"a1_scenarios", "repro_test", a1["repro_target_path"], a1["repro_test_selector"]}
    for name in public:
        text = (out / name).read_text(encoding="utf-8").casefold()
        assert not [s for s in forbidden if s.casefold() in text], (name, [s for s in forbidden if s.casefold() in text])
    assert_exact_workspace(out / "workspace")


def test_cli_verify_a_gt_certifies_both_parts_and_rejects_cheats(meta, capsys):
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
    assert all(r["status"] == "FAIL" for r in a2["base_f2p_results"].values())


def test_grade_paired_a1_validates_three_tree_evidence_for_scoring(meta, tmp_path):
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
    assert evidence["base_status"] == "FAIL" and evidence["base_returncode"] != 0
    assert (evidence["fixed_status"], evidence["fixed_returncode"]) == ("PASS", 0)
    assert evidence["neutral_status"] == "FAIL" and evidence["neutral_returncode"] != 0
    assert set(evidence["neutral_mutated_files"]) == set(PROD_FILES)
    _validate_report(report, 0)
