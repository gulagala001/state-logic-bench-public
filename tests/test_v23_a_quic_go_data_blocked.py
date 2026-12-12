"""Offline CLI release checks for the paired quic-go DATA_BLOCKED task."""

from __future__ import annotations

import hashlib
import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK_ID = "a23_oss_quic_go_zero_limit_data_blocked"
TASK = ROOT / "examples" / "tasks_v2_3" / TASK_ID
BASE = "f661da7d7e01a5e08549066bad114eab91431ef6"
PRODUCTION_FILES = {"flow_controller_connection.go", "framer.go"}


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def slb(command: str, *args: str, expected_exit: int = 0, timeout: float = 120) -> dict:
    run = subprocess.run(
        [sys.executable, "-m", "slb.cli", command, "--task", str(TASK), *args],
        cwd=ROOT, capture_output=True, text=True, timeout=timeout,
    )
    assert run.returncode == expected_exit, (run.args, run.stdout, run.stderr)
    return json.loads(run.stdout)


@pytest.fixture(scope="module")
def metadata():
    return read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth(metadata):
    return read_json(TASK / metadata["a1"]["ground_truth_path"])


@pytest.fixture(scope="module")
def pinned_tree(metadata):
    repo = TASK / metadata["repo_bare_path"]
    records = subprocess.check_output(
        ["git", f"--git-dir={repo}", "ls-tree", "-rz", BASE], timeout=20,
    )
    tree = {}
    for record in records.split(b"\0"):
        if record:
            header, path = record.split(b"\t", 1)
            mode, kind, oid = header.decode("ascii").split()
            assert kind == "blob" and mode in {"100644", "100755"}, record
            tree[path.decode("utf-8")] = (mode, oid)
    assert PRODUCTION_FILES <= tree.keys()
    return tree


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_cli_export_is_exact_base_without_private_assets(tmp_path, metadata, pinned_tree, part):
    manifest = slb("export", "--track", part, "--out", str(tmp_path))
    out = tmp_path / TASK_ID
    prompt_name = f"{part.lower()}_prompt.md"
    public = {"task_public.json", prompt_name}
    a1_public = {"a1_scenarios.json", "a1_schema.json"}
    if part == "A1":
        public |= a1_public
    assert {p.name for p in tmp_path.iterdir()} == {TASK_ID}
    assert {p.name for p in out.iterdir()} == public | {"workspace"}
    assert not out.is_symlink() and not any(p.is_symlink() for p in out.rglob("*"))

    public_metadata = {
        "task_id": TASK_ID, "base_commit": BASE, "part": part, "track": part,
        "task_format": "v2_paired_a", "language": "go", "origin_date": "2026-11-24",
        **{key: metadata[key] for key in ("family", "tier", "quadrant")},
    }
    assert read_json(out / "task_public.json") == public_metadata
    assert manifest == {**public_metadata, "export_dir": str(out.resolve())}
    assert (out / prompt_name).read_bytes() == (TASK / prompt_name).read_bytes()

    provenance = metadata["provenance"]
    selectors = metadata["a2"]["f2p_tests"] + metadata["a2"]["p2p_tests"]
    hidden_files = {selector.split("::", 1)[0] for selector in selectors}
    assert not hidden_files & pinned_tree.keys()
    private = {
        "task.json", "provenance", "f2p_tests", "p2p_tests", metadata["repo_bare_path"],
        metadata["a1"]["runner_path"], metadata["a1"]["ground_truth_path"],
        metadata["a2"]["test_patch_path"], metadata["a2"]["ground_truth_patch_path"],
        "base_outcome", "fixed_outcome", "required_transitions", "forbidden_transitions",
        f"#{provenance['upstream_pr']}", provenance["upstream_url"], provenance["merge_commit"],
        *(Path(path).name for path in hidden_files),
        *(selector.split("::", 1)[1] for selector in selectors),
        f"{'a2' if part == 'A1' else 'a1'}_prompt.md",
    }
    if part == "A1":
        for name in a1_public:
            assert read_json(out / name) == read_json(TASK / name)
        scenarios = read_json(out / "a1_scenarios.json")
        assert set(scenarios) == {"scenarios", "outcome_tokens", "state_machine_spec"}
        assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
    else:
        private |= a1_public | PRODUCTION_FILES | {
            "a1_submission.json", "reconstructed_state_machine", "connectionFlowController",
            "lastBlockedAt", "AppendStreamFrames", "IsNewlyBlocked", "maybeGetDataBlockedFrame",
            "connBlockedStreams", "InvalidByteCount",
        }
    for name in public:
        text = (out / name).read_text(encoding="utf-8").casefold()
        for marker in private:
            assert marker.casefold() not in text, (name, marker)

    workspace = out / "workspace"
    exported = {}
    for path in workspace.rglob("*"):
        mode = path.stat().st_mode
        if stat.S_ISDIR(mode):
            continue
        assert stat.S_ISREG(mode), path
        content = path.read_bytes()
        oid = hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()
        exported[path.relative_to(workspace).as_posix()] = (
            "100755" if mode & stat.S_IXUSR else "100644", oid,
        )
    assert exported == pinned_tree


def test_cli_verify_a_gt_certifies_both_parts(metadata, truth):
    timeout = 2 * metadata["a2"]["budget"]["max_wall_seconds"] + 30
    report = slb("verify-a-gt", timeout=timeout)
    assert (report["task_id"], report["base_commit"]) == (TASK_ID, BASE)
    assert all(report[key] is True for key in ("verified", "a1_certified", "a2_certified")), report

    a1 = report["a1"]
    for phase in ("base", "fixed"):
        assert a1[f"{phase}_outcomes"] == {
            sid: row[f"{phase}_outcome"] for sid, row in truth["scenarios"].items()
        }
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")

    a2 = report["a2"]
    assert all(a2[gate] is True for gate in (
        "base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed",
    )), a2
    assert a2["fixed_verdict"] == "PASS"
    assert a2["base_f2p_results"].keys() == set(metadata["a2"]["f2p_tests"])
    for row in a2["base_f2p_results"].values():
        assert (row["status"], row["returncode"]) == ("FAIL", 1), row


def test_cli_grade_a1_rejects_valid_machine_with_wrong_invariant(tmp_path, metadata, truth):
    sm_truth = truth["state_machine"]
    machine = {
        "entity": sm_truth["entity"], "states": sm_truth["required_states"],
        "transitions": sm_truth["required_transitions"], "broken_invariant": sm_truth["broken_invariant"],
    }
    submission = {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        **{
            key: [aliases[0] for aliases in truth[key].values()]
            for key in ("state_carriers", "affected_entrypoints")
        },
        "reconstructed_state_machine": machine,
    }
    candidate = tmp_path / "a1_submission.json"
    args = ("grade", "--track", "A1", "--candidate", str(candidate), "--fail-on-non-pass")
    candidate.write_text(json.dumps(submission), encoding="utf-8")
    reference = slb(*args)
    assert reference["verdict"] == "PASS", reference
    assert reference["state_machine_breakdown"]["matched"] is True, reference

    public_spec = read_json(TASK / metadata["a1"]["scenarios_path"])["state_machine_spec"]
    wrong_invariant = next((
        token for token in public_spec["invariant_vocabulary"] if token != machine["broken_invariant"]
    ), None)
    assert wrong_invariant is not None, "A1 must have an in-vocabulary alternative invariant"
    machine["broken_invariant"] = wrong_invariant
    candidate.write_text(json.dumps(submission), encoding="utf-8")
    report = slb(*args, expected_exit=1)
    assert (report["task_id"], report["track"]) == (TASK_ID, "A1")
    assert (report["verdict"], report["error_kind"], report["termination_reason"]) == (
        "FAIL", "A1_ABSTRACTION_MISMATCH", "COUNTEREXAMPLE_FOUND",
    ), report
    assert report["scenario_breakdown"] == reference["scenario_breakdown"]
    assert report["equivalence_group_breakdown"] == reference["equivalence_group_breakdown"]
    assert report["state_machine_breakdown"] == {
        "matched": False, "invariant_matched": False, "missing_states": [],
        "missing_transitions": [], "forbidden_transitions_present": [],
    }, report
    assert report["counterexample"] == {"kind": "state_machine_mismatch", **report["state_machine_breakdown"]}
