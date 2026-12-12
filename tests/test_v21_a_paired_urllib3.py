"""Release and grading checks for urllib3's paired v2.1 task."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from slb.v2 import track_a_paired as paired

ROOT = Path(__file__).resolve().parents[1]
TASK_ID = "a21_oss_urllib3_stream_decoder_eof"
TASK = ROOT / "examples" / "tasks_v2_1" / TASK_ID
GROUPS = ("state_carriers", "affected_entrypoints")
EOF_EVENTS = {
    "read_after_transport_eof",
    "stream_checks_closed_transport",
    "eof_during_read_refill",
}


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def metadata():
    return _read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth():
    return _read_json(TASK / "a1_ground_truth.json")


def test_baseline_assets_are_real_copies(metadata, truth):
    assert metadata["task_id"] == TASK_ID
    assert metadata["family"] == "oss_urllib3_stream_decoder_eof"
    assert metadata["quadrant"] == "system_tools_lang"
    assert metadata["origin_date"] == "2026-11-11"
    assert metadata["tier"] == 3
    for name in ("ground_truth.patch", "test.patch", "a1_runner.py", "a2_prompt.md"):
        p = TASK / name
        assert p.is_file() and not p.is_symlink(), name
    copied_repo = TASK / metadata["repo_bare_path"]
    assert copied_repo.is_dir() and not copied_repo.is_symlink()
    assert not any(p.is_symlink() for p in copied_repo.rglob("*"))
    assert (copied_repo / "refs" / ".gitkeep").is_file()

    public = _read_json(TASK / "a1_scenarios.json")
    sm = public.pop("state_machine_spec")
    assert len(public["scenarios"]) == 10
    assert sm["entity"] == "http_response_stream_decoder"
    prompt = (TASK / "a1_prompt.md").read_text(encoding="utf-8")
    for edge in truth["state_machine"]["required_transitions"]:
        assert f'`{edge["event"]}`' in prompt
        assert edge["from_state"] != edge["to_state"]


@pytest.fixture(scope="module")
def pinned_tree(metadata):
    repo = TASK / metadata["repo_bare_path"]
    result = subprocess.run(
        ["git", f"--git-dir={repo}", "ls-tree", "-rtz", "--full-tree", metadata["base_commit"]],
        check=True, capture_output=True, timeout=20,
    )
    entries = {}
    for record in result.stdout.split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            mode, kind, oid = meta.decode("ascii").split()
            entries[path.decode("utf-8")] = (mode, oid if kind == "blob" else "")
    assert "src/urllib3/response.py" in entries
    return entries


def _workspace_tree(workspace: Path) -> dict:
    entries = {}
    for path in workspace.rglob("*"):
        rel = path.relative_to(workspace).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            entries[rel] = ("040000", "")
            continue
        if stat.S_ISLNK(mode):
            git_mode, data = "120000", os.fsencode(os.readlink(path))
        else:
            assert stat.S_ISREG(mode), rel
            git_mode = "100755" if mode & stat.S_IXUSR else "100644"
            data = path.read_bytes()
        blob = f"blob {len(data)}\0".encode("ascii") + data
        entries[rel] = (git_mode, hashlib.sha1(blob).hexdigest())
    return entries


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_contains_only_pinned_tree_and_public_assets(tmp_path, metadata, pinned_tree, part):
    out = tmp_path / part.lower()
    paired.export_paired_a_task(TASK, out, part=part)
    prompt_name = metadata[part.lower()]["prompt_path"]
    public_files = {"task_public.json", prompt_name}
    if part == "A1":
        public_files |= {"a1_scenarios.json", "a1_schema.json"}
    assert {p.name for p in out.iterdir()} == {"workspace", *public_files}
    assert not any(p.is_symlink() for p in out.iterdir())
    assert _workspace_tree(out / "workspace") == pinned_tree
    assert _read_json(out / "task_public.json") == {
        "part": part, "track": part,
        **{key: metadata[key] for key in (
            "task_format", "task_id", "base_commit", "origin_date", "family", "tier", "quadrant",
        )},
    }
    private_markers = {
        "repo_bare", "ground_truth.patch", "test.patch", "a1_runner.py", "a1_ground_truth.json",
        metadata["provenance"]["merge_commit"], metadata["provenance"]["upstream_url"],
        "base_outcome", "fixed_outcome", "required_transitions", "forbidden_transitions",
    }
    private_markers.update(
        selector.split("::")[0]
        for suite in ("f2p_tests", "p2p_tests") for selector in metadata["a2"][suite]
    )
    for name in public_files:
        content = (out / name).read_text(encoding="utf-8").casefold()
        for marker in private_markers:
            assert marker.casefold() not in content, (name, marker)
    prompt = (out / prompt_name).read_bytes()
    assert prompt == (TASK / prompt_name).read_bytes()
    if part == "A1":
        scenarios = _read_json(out / "a1_scenarios.json")
        assert scenarios == _read_json(TASK / "a1_scenarios.json")
        assert set(scenarios) == {"outcome_tokens", "scenarios", "state_machine_spec"}
        assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
        assert set(scenarios["state_machine_spec"]) == {
            "entity", "state_vocabulary", "event_vocabulary", "invariant_vocabulary",
        }
        schema = _read_json(out / "a1_schema.json")
        bundle = paired.load_paired_a_task(TASK)
        assert schema == _read_json(TASK / "a1_schema.json")
        assert schema == paired._submission_schema(paired._scenario_spec(bundle))
        assert set(schema["required"]) == {"scenario_predictions", *GROUPS, "reconstructed_state_machine"}
    else:
        assert prompt == (TASK / "a2_prompt.md").read_bytes()
        text = prompt.decode("utf-8").casefold()
        # Public API names are fine; implementation locations and repair hints are not.
        for spoiler in (
            "response.py", "urllib3.response", "_decoded_buffer", "_has_decoded_content",
            "_uncached_read_occurred", "has_unconsumed_tail", "flush_decoder", "_raw_read",
            "_body", "self._decoder", "_decoder_initialized", "is_fp_closed", "multidecoder",
            "deflatedecoder", "gzipdecoder", "loop condition", "early return", "flush the decoder",
            "a1_prompt.md", "a1_scenarios.json", "a1_schema.json", "a1_submission.json",
            "reconstructed_state_machine",
        ):
            assert spoiler not in text, spoiler


def test_verify_a_gt_cli_certifies_both_parts(metadata, truth):
    result = subprocess.run(
        [sys.executable, "-m", "slb.cli", "verify-a-gt", "--task", str(TASK)],
        cwd=ROOT, capture_output=True, text=True, timeout=150,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    cert = json.loads(result.stdout)
    assert cert["verified"] is True, cert
    assert cert["a1_certified"] is True and cert["a2_certified"] is True, cert
    assert cert["task_id"] == TASK_ID
    assert cert["base_commit"] == metadata["base_commit"]
    a1 = cert["a1"]
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {
            sid: row[f"{version}_outcome"] for sid, row in truth["scenarios"].items()
        }
    assert (a1["violations"], a1["non_violations"]) == (4, 6), a1
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL"), a1

    a2 = cert["a2"]
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    for row in a2["base_f2p_results"].values():
        assert (row["status"], row["returncode"]) == ("FAIL", 1), row


@pytest.fixture
def submission(truth):
    machine = truth["state_machine"]
    return {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        "state_carriers": [
            "`src/urllib3/util/response.py::is_fp_closed()`",
            "HTTPResponse._has_decoded_content", "DeflateDecoder._obj.unconsumed_tail",
            "HTTPResponse._decoded_buffer", "HTTPResponse._body",
        ],
        "affected_entrypoints": ["urllib3.response.HTTPResponse.read", "HTTPResponse.stream"],
        "reconstructed_state_machine": {
            "entity": machine["entity"],
            "states": machine["required_states"],
            "transitions": [row.copy() for row in machine["required_transitions"]],
            "broken_invariant": machine["broken_invariant"],
        },
    }


def _grade_a1(tmp_path: Path, submission: dict) -> dict:
    path = tmp_path / "a1_submission.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    return paired.grade_paired_a1(TASK, path)


def test_a1_accepts_as_is_state_machine(tmp_path, submission):
    report = _grade_a1(tmp_path, submission)
    assert report["verdict"] == "PASS", report
    assert report["coverage"] == ["A1_CERTIFIED(pos=4,neg=6,unknown_excluded=0,sm_reconstructed=true)"]
    assert report["counterexample"] is None
    assert report["state_machine_breakdown"] == {
        "matched": True, "missing_states": [], "missing_transitions": [],
        "forbidden_transitions_present": [], "invariant_matched": True,
    }


@pytest.mark.parametrize("replace_fault_edges", [True, False], ids=["optimistic", "contradictory"])
def test_a1_rejects_healthy_labels_for_fault_edges(tmp_path, submission, replace_fault_edges):
    machine = submission["reconstructed_state_machine"]
    faults = [row for row in machine["transitions"] if row["event"] in EOF_EVENTS]
    assert {(row["event"], row["to_state"], row["status"]) for row in faults} == {
        (event, target, status) for event in EOF_EVENTS for target, status in (
            ("BODY_TRUNCATED", "present_buggy"), ("DECODER_FLUSHING", "missing_recovery"),
        )
    }
    assert {row["from_state"] for row in faults} == {"TRANSPORT_EOF_DECODER_ACTIVE"}
    if replace_fault_edges:
        for row in faults:
            row["status"] = "present_healthy"
    else:
        # Even a complete diagnosis must not also claim that recovery is already healthy.
        machine["transitions"].append({**faults[1], "status": "present_healthy"})
    report = _grade_a1(tmp_path, submission)
    assert report["verdict"] == "FAIL", report
    assert all(row["matched"] for row in report["scenario_breakdown"].values())
    assert all(all(groups.values()) for groups in report["equivalence_group_breakdown"].values())
    assert report["counterexample"]["kind"] == "state_machine_mismatch"
    breakdown = report["state_machine_breakdown"]
    assert breakdown["invariant_matched"] is True
    assert not breakdown["matched"]
    assert len(breakdown["missing_transitions"]) == (len(faults) if replace_fault_edges else 0)
    assert len(breakdown["forbidden_transitions_present"]) == (len(faults) if replace_fault_edges else 1)


def test_a1_requires_state_machine(tmp_path, submission):
    del submission["reconstructed_state_machine"]
    report = _grade_a1(tmp_path, submission)
    assert report["verdict"] == "INVALID", report
    assert report["error_kind"] == "INVALID_A1_SUBMISSION"
    assert "reconstructed_state_machine" in report["error_message"]


def test_a2_ground_truth_patch_passes(metadata):
    patch = TASK / metadata["a2"]["ground_truth_patch_path"]
    report = paired.grade_paired_a2(TASK, patch)
    assert report["verdict"] == "PASS", report
    assert report["official_eligible"] is False  # Trusted local grading, not an official run.
    assert report["stats"]["base_commit"] == metadata["base_commit"]
    for gate, count in (("f2p", 5), ("p2p", 8)):
        assert report["stats"][f"{gate}_passed"] == report["stats"][f"{gate}_total"] == count
        assert f"A2_{gate.upper()}({count}/{count})" in report["coverage"]
