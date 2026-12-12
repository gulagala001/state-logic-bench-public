"""Release certification for the paired SQLAlchemy nested-options task."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from slb.scoring import _validate_report
from slb.v2.track_a_paired import (
    export_paired_a_task,
    grade_paired_a1,
    grade_paired_a2,
    load_paired_a_task,
    verify_paired_a_ground_truth,
)

TASK_ID = "a21_oss_sqlalchemy_nested_options"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
BASE = "1b20ec2056c1bde92c618c5b5507f213b8527483"
FIX = "4766e1e1e62da74c1574f0df95f6cac88a571e8f"
TREE = "524e6863a0eff51b50cea69742d81d165b42b4b0"
LICENSE_BLOB = "903d67495fc6c2017713c754cf16b8f179122ed2"
SESSION = "lib/sqlalchemy/orm/session.py"
HIDDEN_TEST = "tests/test_slb_sqlalchemy_nested_options.py"
GROUPS = ("state_carriers", "affected_entrypoints")


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _git(*args: str) -> bytes:
    return subprocess.check_output(["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=20)


def _blob_oid(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()


@pytest.fixture(scope="module")
def metadata():
    return _json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth(metadata):
    return _json(TASK / metadata["a1"]["ground_truth_path"])


@pytest.fixture(scope="module")
def pinned_tree():
    tree = {}
    for record in _git("ls-tree", "-rtz", "--full-tree", BASE).split(b"\0"):
        if record:
            info, path = record.split(b"\t", 1)
            mode, kind, oid = info.decode("ascii").split()
            assert kind in {"blob", "tree"}, path
            tree[path.decode("utf-8")] = (mode, oid if kind == "blob" else "")
    return tree


def _workspace_tree(workspace: Path) -> dict:
    entries = {}
    for path in workspace.rglob("*"):
        rel = path.relative_to(workspace).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            entries[rel] = ("040000", "")
        else:
            assert stat.S_ISREG(mode), rel
            entries[rel] = ("100755" if mode & stat.S_IXUSR else "100644", _blob_oid(path.read_bytes()))
    return entries


def test_pinned_bare_repository_and_provenance(metadata, pinned_tree):
    assert metadata["task_format"] == "v2_paired_a"
    assert metadata["track"] == "A" and metadata["supported_parts"] == ["A1", "A2"]
    assert metadata["task_id"] == TASK_ID and metadata["base_commit"] == BASE
    assert metadata["origin_date"] == "2026-11-01"
    assert metadata["family"] == "oss_sqlalchemy_nested_options"
    assert metadata["quadrant"] == "system_tools_lang" and metadata["tier"] == 3
    assert metadata["private_anchor"] is False
    assert metadata["repo_bare_path"] == "repo_bare"
    provenance = metadata["provenance"]
    assert provenance["upstream_repo"] == "sqlalchemy/sqlalchemy"
    assert provenance["upstream_issue"] == 13745
    assert provenance["upstream_issue_url"] == "https://github.com/sqlalchemy/sqlalchemy/issues/13745"
    assert provenance["base_commit"] == BASE and provenance["fix_commit"] == FIX
    assert provenance["code_path"] == SESSION
    assert provenance["license"] == "MIT" and provenance["license_git_blob"] == LICENSE_BLOB
    assert provenance["base_repo_tree_sha"] == TREE
    assert _git("rev-parse", "--is-bare-repository", "--is-shallow-repository").splitlines() == [b"true", b"true"]
    assert _git("rev-parse", "HEAD", "HEAD^{tree}").decode().splitlines() == [BASE, TREE]
    assert _git("rev-list", "--all").decode().splitlines() == [BASE]
    assert _git("remote") == b""
    assert not (TASK / "repo_bare" / "objects" / "info" / "alternates").exists()
    _git("fsck", "--full", "--strict")
    assert pinned_tree[SESSION] == ("100644", provenance["base_code_git_blob"])
    assert pinned_tree["LICENSE"] == ("100644", LICENSE_BLOB)
    assert "AUTHORS" in pinned_tree and HIDDEN_TEST not in pinned_tree
    assert b"Permission is hereby granted, free of charge" in _git("show", "HEAD:LICENSE")


@pytest.mark.parametrize("anchor", [None, 0, "true"])
def test_paired_task_rejects_non_boolean_private_anchor(tmp_path, metadata, anchor):
    (tmp_path / "task.json").write_text(json.dumps({**metadata, "private_anchor": anchor}), encoding="utf-8")
    with pytest.raises(ValueError, match="private_anchor must be a boolean"):
        load_paired_a_task(tmp_path)


def test_paired_task_private_anchor_blocks_export(tmp_path, metadata):
    bundle_dir = tmp_path / "priv_task"
    shutil.copytree(TASK, bundle_dir)
    (bundle_dir / "task.json").write_text(json.dumps({**metadata, "private_anchor": True}), encoding="utf-8")
    loaded = load_paired_a_task(bundle_dir)
    assert loaded.private_anchor is True
    with pytest.raises(ValueError, match="Cannot export private anchor"):
        export_paired_a_task(bundle_dir, tmp_path / "out_a1", part="A1")


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_is_exact_pinned_tree_and_public_assets_only(tmp_path, metadata, truth, pinned_tree, part):
    out = tmp_path / part
    export_paired_a_task(TASK, out, part=part)
    prompt = metadata[part.lower()]["prompt_path"]
    public = {"task_public.json", prompt}
    if part == "A1":
        public |= {"a1_scenarios.json", "a1_schema.json"}
    assert {p.name for p in out.iterdir()} == {"workspace", *public}
    assert not any(p.is_symlink() for p in out.iterdir())
    assert _workspace_tree(out / "workspace") == pinned_tree
    assert _json(out / "task_public.json") == {
        "task_format": "v2_paired_a", "task_id": TASK_ID, "base_commit": BASE,
        "track": part, "part": part,
        **{key: metadata[key] for key in ("origin_date", "family", "tier", "quadrant")},
    }
    provenance = metadata["provenance"]
    a2 = metadata["a2"]
    private_markers = {
        FIX, provenance["upstream_url"], provenance["upstream_issue_url"],
        *provenance["related_issue_urls"],
        "task.json", "repo_bare", "a1_ground_truth.json", "a1_runner.py",
        "ground_truth.patch", "test.patch", HIDDEN_TEST, Path(HIDDEN_TEST).name,
        *a2["f2p_tests"], *a2["p2p_tests"],
    }
    for name in public:
        content = (out / name).read_text(encoding="utf-8").casefold()
        assert not any(marker.casefold() in content for marker in private_markers), name
        if name != "task_public.json":
            assert (out / name).read_bytes() == (TASK / name).read_bytes()

    if part == "A2":
        content = (out / prompt).read_text(encoding="utf-8").casefold()
        spoilers = (
            SESSION, "session.py", "sessiontransaction", "_connection_for_bind", "_connections",
            "_parent", "conn_exec_opts", "provisioning_connection", "local_connect",
            "a1_prompt", "a1_scenarios", "a1_schema", "a1_submission",
        )
        for spoiler in spoilers:
            assert spoiler.casefold() not in content, spoiler
        return

    scenarios = _json(out / "a1_scenarios.json")
    assert set(scenarios) == {"outcome_tokens", "scenarios", "state_machine_spec"}
    ids = [row["id"] for row in scenarios["scenarios"]]
    assert len(ids) == 10 and set(ids) == truth["scenarios"].keys()
    assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
    spec = scenarios["state_machine_spec"]
    assert set(spec) == {"entity", "state_vocabulary", "event_vocabulary", "invariant_vocabulary"}
    schema = _json(out / "a1_schema.json")
    assert set(schema["required"]) == {"scenario_predictions", *GROUPS, "reconstructed_state_machine"}
    assert schema["properties"]["scenario_predictions"]["required"] == ids
    assert schema["$defs"]["prediction"]["properties"]["observed_outcome"]["enum"] == scenarios["outcome_tokens"]
    machine = schema["properties"]["reconstructed_state_machine"]
    assert set(machine["required"]) == {"entity", "states", "transitions", "broken_invariant"}
    assert machine["properties"] == {
        "entity": {"const": spec["entity"]},
        "states": {"type": "array", "minItems": 2, "uniqueItems": True,
                   "items": {"enum": spec["state_vocabulary"]}},
        "transitions": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/transition"}},
        "broken_invariant": {"enum": spec["invariant_vocabulary"]},
    }
    assert schema["$defs"]["transition"]["properties"] == {
        "from_state": {"enum": spec["state_vocabulary"]},
        "event": {"enum": spec["event_vocabulary"]},
        "to_state": {"enum": spec["state_vocabulary"]},
        "status": {"enum": ["present_healthy", "present_buggy", "missing_recovery"]},
    }


def test_ground_truth_patch_has_exact_upstream_runtime_blob(tmp_path, metadata):
    patch = TASK / metadata["a2"]["ground_truth_patch_path"]
    headers = [line for line in patch.read_text(encoding="utf-8").splitlines() if line.startswith("diff --git ")]
    assert headers == [f"diff --git a/{SESSION} b/{SESSION}"]
    source = tmp_path / SESSION
    source.parent.mkdir(parents=True)
    source.write_bytes(_git("show", f"{BASE}:{SESSION}"))
    subprocess.run(["git", "apply", str(patch)], cwd=tmp_path, check=True, capture_output=True, timeout=20)
    assert _blob_oid(source.read_bytes()) == metadata["provenance"]["fix_code_git_blob"]
    assert _blob_oid(source.read_bytes()) == "f546152a4fe84891351299032a7b127b7c2bae2b"


def test_verifier_certifies_executed_base_fixed_contrast(metadata, truth):
    cert = verify_paired_a_ground_truth(TASK)
    for flag in ("verified", "a1_certified", "a2_certified"):
        assert cert[flag] is True, cert
    assert cert["task_id"] == TASK_ID and cert["base_commit"] == BASE
    a1, a2 = cert["a1"], cert["a2"]
    for phase in ("base", "fixed"):
        assert a1[f"{phase}_outcomes"] == {
            sid: row[f"{phase}_outcome"] for sid, row in truth["scenarios"].items()
        }
    assert (a1["violations"], a1["non_violations"]) == (5, 5)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    f2p, p2p = (metadata["a2"][f"{kind}_tests"] for kind in ("f2p", "p2p"))
    assert len(set(f2p)) == len(set(p2p)) == 5 and set(f2p).isdisjoint(p2p)
    assert all(s.startswith(f"{HIDDEN_TEST}::test_") for s in f2p + p2p)
    assert a2["fixed_verdict"] == "PASS" and set(a2["base_f2p_results"]) == set(f2p)
    for result in a2["base_f2p_results"].values():
        assert (result["status"], result["returncode"]) == ("FAIL", 1), result


@pytest.fixture
def submission(truth):
    machine = truth["state_machine"]
    return {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        **{section: [aliases[-1] for aliases in truth[section].values()] for section in GROUPS},
        "reconstructed_state_machine": {
            "entity": machine["entity"], "states": list(machine["required_states"]),
            "transitions": [edge.copy() for edge in machine["required_transitions"]],
            "broken_invariant": machine["broken_invariant"],
        },
    }


def _grade_a1(tmp_path, submission, verdict):
    path = tmp_path / "submission.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    report = grade_paired_a1(TASK, path)
    assert (report["task_id"], report["track"], report["verdict"]) == (TASK_ID, "A1", verdict), report
    return report


def test_a1_accepts_explicit_as_is_machine(tmp_path, submission):
    report = _grade_a1(tmp_path, submission, "PASS")
    assert report["counterexample"] is None
    assert report["state_machine_breakdown"]["matched"] is True
    assert report["coverage"] == ["A1_CERTIFIED(pos=5,neg=5,unknown_excluded=0,sm_reconstructed=true)"]


def test_a1_rejects_optimistic_scenario_predictions(tmp_path, submission, truth):
    submission["scenario_predictions"] = {
        sid: {"observed_outcome": row["fixed_outcome"], "violates_contract": False}
        for sid, row in truth["scenarios"].items()
    }
    report = _grade_a1(tmp_path, submission, "FAIL")
    assert report["state_machine_breakdown"]["matched"] is True
    example = report["counterexample"]
    assert example["kind"] == "scenario_mismatch"
    assert example["matches"] == {"observed_outcome": False, "violates_contract": False}


@pytest.mark.parametrize("mutation", ["omit_bug", "add_forbidden", "wrong_invariant"])
def test_a1_checks_state_machine_even_when_predictions_are_correct(tmp_path, submission, truth, mutation):
    machine = submission["reconstructed_state_machine"]
    missing, forbidden = [], []
    edge_keys = ("from_state", "event", "to_state", "status")
    if mutation == "omit_bug":
        edge = next(row for row in machine["transitions"] if row["status"] == "present_buggy")
        machine["transitions"].remove(edge)
        missing = [[edge[key] for key in edge_keys]]
    elif mutation == "add_forbidden":
        edge = truth["state_machine"]["forbidden_transitions"][0]
        machine["transitions"].append(edge)
        forbidden = [[edge[key] for key in edge_keys]]
    else:
        invariants = _json(TASK / "a1_scenarios.json")["state_machine_spec"]["invariant_vocabulary"]
        machine["broken_invariant"] = next(value for value in invariants if value != machine["broken_invariant"])
    report = _grade_a1(tmp_path, submission, "FAIL")
    expected_ce = {
        "kind": "state_machine_mismatch", "missing_states": [], "missing_transitions": missing,
        "forbidden_transitions_present": forbidden, "invariant_matched": mutation != "wrong_invariant",
        "matched": False,
    }
    if mutation == "add_forbidden":
        expected_ce["conflicting_transition_statuses"] = [[edge[key] for key in edge_keys[:-1]]]
    assert report["counterexample"] == expected_ce


def test_a1_requires_reconstructed_state_machine(tmp_path, submission):
    del submission["reconstructed_state_machine"]
    report = _grade_a1(tmp_path, submission, "INVALID")
    assert report["error_kind"] == "INVALID_A1_SUBMISSION"


@pytest.mark.parametrize("section", GROUPS)
def test_a1_rejects_missing_equivalence_group(tmp_path, submission, truth, section):
    group = next(iter(truth[section]))
    submission[section].pop(0)
    report = _grade_a1(tmp_path, submission, "FAIL")
    assert report["counterexample"] == {
        "kind": "missing_equivalence_group", "section": section, "group_id": group,
    }


def _grade_a2(patch: Path, verdict: str) -> dict:
    report = grade_paired_a2(TASK, patch)
    assert (report["task_id"], report["track"], report["verdict"]) == (TASK_ID, "A2", verdict), report
    validated, _ = _validate_report(json.loads(json.dumps(report, allow_nan=False)), 0)
    assert validated == report
    return report


def test_a2_accepts_reference_repair(metadata):
    report = _grade_a2(TASK / metadata["a2"]["ground_truth_patch_path"], "PASS")
    assert report["stats"]["base_commit"] == BASE
    assert report["stats"]["candidate_files_touched"] == [SESSION]
    assert report["official_eligible"] is False
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["coverage"] == ["A2_F2P(5/5)", "A2_P2P(5/5)"]
    for kind in ("f2p", "p2p"):
        assert report["stats"][f"{kind}_total"] == report["stats"][f"{kind}_passed"] == 5


def test_a2_rejects_isolation_only_repair(tmp_path):
    # Guard just the isolation change, leaving the logging-token defects intact.
    before = _git("show", f"{BASE}:{SESSION}").decode("utf-8")
    old = "                if conn_exec_opts:\n                    conn = conn.execution_options(**conn_exec_opts)"
    assert before.count(old) == 1
    after = before.replace(old, "                if self.nested:\n"
                           "                    conn_exec_opts.pop(\"isolation_level\", None)\n" + old)
    patch = tmp_path / "isolation_only.patch"
    patch.write_text(f"diff --git a/{SESSION} b/{SESSION}\n" + "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True), f"a/{SESSION}", f"b/{SESSION}",
    )), encoding="utf-8")
    report = _grade_a2(patch, "FAIL")
    assert report["error_kind"] == "A2_F2P_FAIL"
    example = report["counterexample"]
    assert (example["failed_suite"], example["returncode"]) == ("f2p", 1)
    failed = re.findall(r"^FAILED (\S+)", example["stdout_tail"], re.MULTILINE)
    assert failed and not any("isolation" in name for name in failed)


def test_a2_rejects_empty_patch(tmp_path):
    patch = tmp_path / "empty.patch"
    patch.write_bytes(b"")
    assert _grade_a2(patch, "FAIL")["error_kind"] == "EMPTY_CANDIDATE_PATCH"


def test_a2_rejects_hidden_test_edits(tmp_path):
    patch = tmp_path / "test_edit.patch"
    patch.write_text(
        f"diff --git a/{HIDDEN_TEST} b/{HIDDEN_TEST}\nnew file mode 100644\n"
        f"--- /dev/null\n+++ b/{HIDDEN_TEST}\n@@ -0,0 +1 @@\n+# candidate test change\n",
        encoding="utf-8",
    )
    report = _grade_a2(patch, "INVALID")
    assert report["error_kind"] == "INVALID_CANDIDATE_PATCH"
    assert HIDDEN_TEST in report["error_message"]
