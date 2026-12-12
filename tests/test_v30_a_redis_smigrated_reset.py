"""Offline release checks for the redis-py #4728 paired regression task."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from slb.cli import main as cli_main
from slb.sandbox import SandboxConfig
from slb.scoring import _validate_report
from slb.v2.track_a_paired import (
    grade_paired_a1,
    load_paired_a_task,
    verify_paired_a_ground_truth,
)

TASK_ID = "a30_oss_redis_async_cluster_smigrated_reset"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v3_0" / TASK_ID
UPSTREAM_BASE = "7eb74b7a13ba87a674ceca575666d9a743cb0e80"
MERGE = "db31d005d7862ba29d1693a535bbf01b884054c2"
FROZEN = "432e3171c876e4c8a913fbbf4bdc26fa028dc172"
MERGED_BLOBS = {
    "redis/_parsers/base.py": "af8a12b055313221f1293ecdf8a6a71ce56c6df1",
    "redis/asyncio/maint_notifications.py": "938b3a52061b0733632d8e1d45665afe951daf45",
}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def bundle():
    return load_paired_a_task(TASK)


def git(bundle, *args):
    return subprocess.check_output(["git", f"--git-dir={bundle.repo_bare_path}", *args], timeout=15)


def blob_oid(data):
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()


def test_provenance_and_reference_patch(bundle, tmp_path):
    assert (bundle.provenance["upstream_repo"], bundle.provenance["upstream_pr"]) == ("redis/redis-py", 4728)
    assert (bundle.provenance["base_commit"], bundle.provenance["merge_commit"]) == (UPSTREAM_BASE, MERGE)
    assert bundle.base_commit == FROZEN
    assert git(bundle, "rev-parse", "--is-shallow-repository").strip() == b"false"
    assert git(bundle, "rev-list", "--parents", "--all").decode().splitlines() == [FROZEN]
    # This is the upstream redis/ production tree. Only the live integration suite was omitted.
    assert git(bundle, "rev-parse", f"{FROZEN}:redis").decode().strip() == "5872abfe58708edff6e0cff20f2d4237a8e5d77b"
    for rel in MERGED_BLOBS:
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(git(bundle, "show", f"{FROZEN}:{rel}"))
    subprocess.run(
        ["git", "apply", "--no-index", str(bundle.a2.ground_truth_patch_path)], cwd=tmp_path, check=True, timeout=10,
    )
    assert {rel: blob_oid((tmp_path / rel).read_bytes()) for rel in MERGED_BLOBS} == MERGED_BLOBS


def assert_frozen_workspace(workspace, bundle):
    # Check directory entries, file bytes, and link targets, not just the absence of known private filenames.
    assert workspace.is_dir() and not workspace.is_symlink()
    expected = {}
    for entry in git(bundle, "ls-tree", "-rtz", FROZEN).split(b"\0"):
        if entry:
            info, name = entry.split(b"\t", 1)
            mode, _, oid = info.decode("ascii").split()
            expected[name.decode()] = (mode, oid)
    paths = {p.relative_to(workspace).as_posix(): p for p in workspace.rglob("*")}
    assert paths.keys() == expected.keys()
    for name, path in paths.items():
        mode, oid = expected[name]
        actual = path.lstat().st_mode
        if mode == "040000":
            assert stat.S_ISDIR(actual), name
        elif mode == "120000":
            assert stat.S_ISLNK(actual) and path.resolve(strict=True).is_relative_to(workspace.resolve()), name
            assert blob_oid(os.fsencode(os.readlink(path))) == oid, name
        else:
            assert stat.S_ISREG(actual), name
            assert ("100755" if actual & stat.S_IXUSR else "100644") == mode, name
            assert blob_oid(path.read_bytes()) == oid, name


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_slb_export_is_leak_free(bundle, part, tmp_path, capsys):
    dest = tmp_path / "export"
    assert cli_main(["export", "--task", str(TASK), "--track", part, "--out", str(dest)]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert {p.name for p in dest.iterdir()} == {TASK_ID}
    out = dest / TASK_ID
    prompt = f"{part.lower()}_prompt.md"
    public = {prompt, "task_public.json"}
    metadata = {k: getattr(bundle, k) for k in ("task_id", "task_format", "family", "origin_date", "tier", "quadrant")}
    metadata.update(track=part, part=part, base_commit=FROZEN)
    if part == "A1":
        public |= {"a1_schema.json", "a1_scenarios.json"}
        metadata.update(
            a1_mode="exec_repro", repro_target_path=bundle.a1.repro_target_path,
            repro_test_selector=bundle.a1.repro_test_selector, repro_test_command=list(bundle.a1.repro_test_command),
        )
        scenarios = read_json(out / "a1_scenarios.json")
        assert scenarios == read_json(bundle.a1.scenarios_path)
        assert set(scenarios) == {"scenarios", "outcome_tokens"}
        assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
        schema = read_json(out / "a1_schema.json")
        assert schema == read_json(bundle.a1.schema_path)
        assert set(schema["required"]) == {"scenario_predictions", "repro_test"}
    assert not out.is_symlink() and not any(p.is_symlink() for p in out.iterdir())
    assert {p.name for p in out.iterdir()} == public | {"workspace"}
    assert read_json(out / "task_public.json") == metadata
    assert manifest == {**metadata, "export_dir": str(out.resolve())}
    authored_prompt = bundle.a1.prompt_path if part == "A1" else bundle.a2.prompt_path
    assert (out / prompt).read_bytes() == authored_prompt.read_bytes()
    private_markers = [
        UPSTREAM_BASE, MERGE, "4728", "ground_truth", "base_outcome", "fixed_outcome",
        bundle.a1.runner_path.name, bundle.a1.reference_repro_path.name, bundle.a2.test_patch_path.name,
        *bundle.a2.f2p_tests, *bundle.a2.p2p_tests,
    ]
    if part == "A2":
        private_markers += [
            *MERGED_BLOBS, "maintenance_push_handler_func", "nodes_manager", "_refresh_topology",
            bundle.a1.repro_target_path,
        ]
    for filename in public:
        text = (out / filename).read_text(encoding="utf-8").casefold()
        for marker in private_markers:
            assert marker.casefold() not in text, (filename, marker)
    assert_frozen_workspace(out / "workspace", bundle)


def test_both_parts_certify(bundle):
    cert = verify_paired_a_ground_truth(TASK, a2_sandbox=SandboxConfig(mode="local"))
    assert cert["verified"] and cert["a1_certified"] and cert["a2_certified"], cert
    a1 = cert["a1"]
    assert a1["a1_mode"] == "exec_repro"
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    assert min(a1["violations"], a1["non_violations"]) >= 3
    truth = read_json(bundle.a1.ground_truth_path)["scenarios"]
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {sid: row[f"{version}_outcome"] for sid, row in truth.items()}
    a2 = cert["a2"]
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(bundle.a2.f2p_tests)
    for case in a2["base_f2p_results"].values():
        assert (case["status"], case["returncode"]) == ("FAIL", 1), case


@pytest.mark.parametrize(("candidate", "error", "statuses"), [
    ("reference", None, ("FAIL", "PASS", "FAIL")),
    ("always_pass", "A1_REPRO_PASSED_ON_BASE", ("PASS",)),
    ("always_fail", "A1_REPRO_FAILED_ON_FIXED", ("FAIL", "FAIL")),
    ("source_hash", "A1_REPRO_CHEAT_DETECTED", ("FAIL", "PASS", "PASS")),
])
def test_grades_reproducer_with_correct_predictions(bundle, tmp_path, candidate, error, statuses):
    cfg = bundle.a1
    fn = cfg.repro_test_selector.split("::")[1]
    if candidate == "reference":
        code = cfg.reference_repro_path.read_text(encoding="utf-8")
    elif candidate == "source_hash":
        # This deliberately *nonbehavioral* test distinguishes base from fixed, but also passes on
        # a base modified only by a neutral comment. It must never earn credit for understanding.
        rel = "redis/asyncio/maint_notifications.py"
        digest = hashlib.sha256(git(bundle, "show", f"{FROZEN}:{rel}")).hexdigest()
        code = (
            f"import hashlib\nfrom pathlib import Path\n\ndef {fn}():\n"
            f"    assert hashlib.sha256(Path({rel!r}).read_bytes()).hexdigest() != {digest!r}\n"
        )
    else:
        code = f"def {fn}():\n    assert {candidate == 'always_pass'}\n"

    predictions = {
        sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
        for sid, row in read_json(cfg.ground_truth_path)["scenarios"].items()
    }
    submission = tmp_path / "candidate.json"
    submission.write_text(json.dumps({
        "scenario_predictions": predictions,
        "repro_test": {"path": cfg.repro_target_path, "content": code},
    }), encoding="utf-8")
    report = grade_paired_a1(TASK, submission, sandbox=SandboxConfig(mode="local"))
    assert (report["verdict"], report.get("error_kind")) == ("FAIL" if error else "PASS", error), report
    _validate_report(report, 0)
    assert report["official_eligible"] is False
    assert set(report["scenario_breakdown"]) == set(predictions)
    assert all(row["matched"] for row in report["scenario_breakdown"].values())
    for tree, expected in zip(("base", "fixed", "neutral"), statuses):
        assert report["repro_breakdown"][f"{tree}_status"] == expected
