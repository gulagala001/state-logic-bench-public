"""Certification, isolation, and grading checks for the paired AnyIO task."""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from slb.v2.track_a_paired import export_paired_a_task, grade_paired_a1, grade_paired_a2

TASK_ID = "a21_oss_anyio_memory_stream_close_wakeup"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
BASE = "02ff4f85650413b1c4d12aeafa0a4f9290766393"
MEMORY = "src/anyio/streams/memory.py"
HIDDEN_TEST = "tests/test_slb_memory_stream_close_wakeup.py"
ALIASES = {
    "state_carriers": {
        "local_closed_flag": "`src/anyio/streams/memory.py::MemoryObjectReceiveStream._closed`",
        "shared_channel_reference": "MemoryObjectSendStream._state",
        "open_send_count": "anyio.streams.memory._MemoryObjectStreamState.open_send_channels",
        "open_receive_count": "./src/anyio/streams/memory.py:_MemoryObjectStreamState.open_receive_channels",
        "pending_sends": "_state.waiting_senders",
        "pending_receives": "waiting_receivers",
        "buffered_items": "memory.py::_MemoryObjectStreamState.buffer",
        "directly_delivered_item": "receiver.item",
    },
    "affected_entrypoints": {
        "blocking_send": "`memory.py::MemoryObjectSendStream.send()`",
        "nonblocking_send": "anyio.streams.memory.MemoryObjectSendStream.send_nowait",
        "close_send_handle": "MemoryObjectSendStream.aclose",
        "clone_send_handle": "src/anyio/streams/memory.py:MemoryObjectSendStream.clone",
        "blocking_receive": "MemoryObjectReceiveStream.receive",
        "nonblocking_receive": "memory.MemoryObjectReceiveStream.receive_nowait",
        "close_receive_handle": "anyio.streams.memory.MemoryObjectReceiveStream.aclose",
        "clone_receive_handle": "src.anyio.streams.memory.MemoryObjectReceiveStream.clone",
    },
}


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def metadata():
    return read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth(metadata):
    return read_json(TASK / metadata["a1"]["ground_truth_path"])


def git(*args: str) -> bytes:
    return subprocess.check_output(
        ["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=15,
    )


@pytest.fixture(scope="module")
def pinned_tree():
    tree = {}
    for record in git("ls-tree", "-rtz", "--full-tree", BASE).split(b"\0"):
        if record:
            info, path = record.split(b"\t", 1)
            mode, kind, oid = info.decode("ascii").split()
            tree[path.decode("utf-8")] = (mode, oid if kind == "blob" else "")
    assert MEMORY in tree
    return tree


def workspace_tree(workspace: Path) -> dict:
    tree = {}
    for path in workspace.rglob("*"):
        rel = path.relative_to(workspace).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            tree[rel] = ("040000", "")
        else:
            assert stat.S_ISREG(mode), rel
            data = path.read_bytes()
            blob = f"blob {len(data)}\0".encode("ascii") + data
            tree[rel] = ("100755" if mode & stat.S_IXUSR else "100644", hashlib.sha1(blob).hexdigest())
    return tree


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_only_public_assets_and_exact_pinned_tree(tmp_path, metadata, truth, pinned_tree, part):
    out = tmp_path / part
    export_paired_a_task(TASK, out, part=part)
    prompt_name = f"{part.lower()}_prompt.md"
    public_files = {prompt_name, "task_public.json"}
    if part == "A1":
        public_files |= {"a1_scenarios.json", "a1_schema.json"}
    assert {p.name for p in out.iterdir()} == public_files | {"workspace"}
    assert workspace_tree(out / "workspace") == pinned_tree
    assert read_json(out / "task_public.json") == {
        "task_format": "v2_paired_a", "task_id": TASK_ID, "base_commit": BASE,
        "track": part, "part": part,
        **{key: metadata[key] for key in ("origin_date", "family", "tier", "quadrant")},
    }
    provenance = metadata["provenance"]
    private_markers = {
        "task.json", "repo_bare", "a1_ground_truth.json", "a1_runner.py",
        "ground_truth.patch", "test.patch", HIDDEN_TEST, Path(HIDDEN_TEST).name,
        provenance["merge_commit"], provenance["upstream_url"], provenance["upstream_issue_url"],
        *provenance["related_issue_urls"],
        *metadata["a2"]["f2p_tests"], *metadata["a2"]["p2p_tests"],
    }
    for name in public_files:
        public_text = (out / name).read_text(encoding="utf-8").casefold()
        for marker in private_markers:
            assert marker.casefold() not in public_text, (name, marker)
        if name != "task_public.json":
            assert (out / name).read_bytes() == (TASK / name).read_bytes()

    if part == "A1":
        scenarios = read_json(out / "a1_scenarios.json")
        assert set(scenarios) == {"outcome_tokens", "scenarios", "state_machine_spec"}
        assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
        assert {row["id"] for row in scenarios["scenarios"]} == truth["scenarios"].keys()
        assert scenarios["state_machine_spec"]["entity"] == "memory_object_stream"
        assert "reconstructed_state_machine" in read_json(out / "a1_schema.json")["required"]


def test_a2_prompt_is_symptom_only():
    prompt = (TASK / "a2_prompt.md").read_text(encoding="utf-8").casefold()
    assert all(word in prompt for word in ("blocked", "reading", "writing", "clones", "closed-resource error"))
    for spoiler in (
        "src/anyio", "anyio.streams", "memory.py", "_state", "_closed", "_waiters",
        "waiting_receivers", "waiting_senders", "open_send_streams", "open_receive_streams",
        "open_send_channels", "open_receive_channels", "memoryobjectsendstream",
        "memoryobjectreceivestream", "_memoryobjectitemreceiver", "send_nowait", "receive_nowait",
        "a1_", "#1391", "#1389", "#1415", "#1443", "github.com",
    ):
        assert spoiler not in prompt, spoiler
    assert not re.search(r"\b\w+\.py\b|\b\w+\(\)", prompt)


def test_verify_a_gt_cli_certifies_both_parts(metadata, truth):
    assert metadata["base_commit"] == BASE
    assert (metadata["origin_date"], metadata["tier"], metadata["quadrant"]) == (
        "2026-10-31", 3, "system_tools_lang",
    )
    result = subprocess.run(
        [sys.executable, "-m", "slb.cli", "verify-a-gt", "--task", str(TASK)],
        capture_output=True, text=True, timeout=150,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    cert = json.loads(result.stdout)
    assert cert["task_id"] == TASK_ID and cert["base_commit"] == BASE
    assert cert["verified"] is cert["a1_certified"] is cert["a2_certified"] is True, cert
    a1, a2 = cert["a1"], cert["a2"]
    cases = truth["scenarios"]
    for phase in ("base", "fixed"):
        assert a1[f"{phase}_outcomes"] == {sid: row[f"{phase}_outcome"] for sid, row in cases.items()}
    assert len(cases) == 10
    assert a1["violations"] == sum(row["violates_contract"] for row in cases.values()) >= 4
    assert a1["non_violations"] == len(cases) - a1["violations"] >= 4
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    assert len(a2["base_f2p_results"]) >= 4 and len(metadata["a2"]["p2p_tests"]) >= 6
    for case in a2["base_f2p_results"].values():
        assert (case["status"], case["returncode"]) == ("FAIL", 1), case


@pytest.fixture
def submission(truth):
    machine = truth["state_machine"]
    for section, groups in ALIASES.items():
        assert groups.keys() == truth[section].keys()
    return {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        **{section: list(groups.values()) for section, groups in ALIASES.items()},
        "reconstructed_state_machine": {
            "entity": machine["entity"],
            "states": machine["required_states"].copy(),
            "transitions": [row.copy() for row in machine["required_transitions"]],
            "broken_invariant": machine["broken_invariant"],
        },
    }


def grade_a1(tmp_path: Path, submission: dict, verdict: str) -> dict:
    path = tmp_path / "a1_submission.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    report = grade_paired_a1(TASK, path)
    assert (report["track"], report["verdict"]) == ("A1", verdict), report
    return report


def test_a1_accepts_as_is_reconstruction_with_qualified_aliases(tmp_path, submission):
    report = grade_a1(tmp_path, submission, "PASS")
    assert report["counterexample"] is None and report["state_machine_breakdown"]["matched"]


def test_a1_rejects_repaired_predictions_even_with_correct_state_machine(tmp_path, submission, truth):
    submission["scenario_predictions"] = {
        sid: {"observed_outcome": row["fixed_outcome"], "violates_contract": False}
        for sid, row in truth["scenarios"].items()
    }
    report = grade_a1(tmp_path, submission, "FAIL")
    assert report["counterexample"]["kind"] == "scenario_mismatch"
    assert report["state_machine_breakdown"]["matched"]


@pytest.mark.parametrize("mutation", ["omit", "optimistic", "contradictory"])
def test_a1_rejects_incorrect_state_machine_even_with_correct_predictions(tmp_path, submission, mutation):
    transitions = submission["reconstructed_state_machine"]["transitions"]
    edge = next(row for row in transitions if row["status"] == "missing_recovery")
    edge_key = [edge[k] for k in ("from_state", "event", "to_state", "status")]
    if mutation != "contradictory":
        transitions.remove(edge)
    if mutation != "omit":
        transitions.append({**edge, "status": "present_healthy"})
    report = grade_a1(tmp_path, submission, "FAIL")
    assert all(row["matched"] for row in report["scenario_breakdown"].values())
    example = report["counterexample"]
    assert example["kind"] == "state_machine_mismatch"
    assert example["missing_transitions"] == ([] if mutation == "contradictory" else [edge_key])
    assert example["forbidden_transitions_present"] == (
        [] if mutation == "omit" else [[*edge_key[:-1], "present_healthy"]]
    )


@pytest.mark.parametrize("section", list(ALIASES))
def test_a1_rejects_missing_symbol_group(tmp_path, submission, section):
    group = next(iter(ALIASES[section]))
    submission[section].remove(ALIASES[section][group])
    report = grade_a1(tmp_path, submission, "FAIL")
    assert report["counterexample"] == {
        "kind": "missing_equivalence_group", "section": section, "group_id": group,
    }


def test_a2_accepts_reference_repair(metadata):
    report = grade_paired_a2(TASK, TASK / metadata["a2"]["ground_truth_patch_path"])
    assert report["verdict"] == "PASS", report
    assert report["official_eligible"] is False  # Trusted host-local regression test.
    assert report["stats"]["candidate_files_touched"] == [MEMORY]
    for kind in ("f2p", "p2p"):
        count = len(metadata["a2"][f"{kind}_tests"])
        assert report["stats"][f"{kind}_total"] == report["stats"][f"{kind}_passed"] == count


def test_a2_rejects_empty_patch(tmp_path):
    candidate = tmp_path / "empty.patch"
    candidate.write_bytes(b"")
    report = grade_paired_a2(TASK, candidate)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", "EMPTY_CANDIDATE_PATCH"), report


@pytest.mark.parametrize("target", [HIDDEN_TEST, "tests/streams/test_memory.py"])
def test_a2_rejects_protected_file_edit(tmp_path, pinned_tree, target):
    header = f"diff --git a/{target} b/{target}\n"
    if target in pinned_tree:
        before = git("show", f"{BASE}:{target}").decode("utf-8").splitlines(keepends=True)
        old_name = f"a/{target}"
    else:
        assert target == HIDDEN_TEST
        before, old_name = [], "/dev/null"
        header += "new file mode 100644\n"
    edit = header + "".join(difflib.unified_diff(
        before, ["# Candidate test edit\n", *before], old_name, f"b/{target}",
    ))
    repair = (TASK / "ground_truth.patch").read_text(encoding="utf-8")
    candidate = tmp_path / "protected.patch"
    candidate.write_text(repair + edit, encoding="utf-8")
    report = grade_paired_a2(TASK, candidate)
    assert (report["verdict"], report["error_kind"]) == ("INVALID", "INVALID_CANDIDATE_PATCH"), report
    assert target in report["error_message"], report
