"""Release and certification checks for the paired Tornado task."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from slb.v2.track_a_paired import (
    _scenario_spec,
    _submission_schema,
    export_paired_a_task,
    grade_paired_a1,
    grade_paired_a2,
    load_paired_a_task,
)

TASK_ID = "a21_oss_tornado_tcpclient_cancel_leak"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
BASE = "159ea61d48de482a27f35282d5ea1d8ef4e8fb6f"
MERGE = "3ab3a34ec4fe2164fe7269f3ace051b67621482e"
SOURCE = "tornado/tcpclient.py"
HIDDEN_TEST = "tests/test_slb_tcpclient_cancel_leak.py"
GROUP_ALIASES = {
    "state_carriers": {
        "tcp_attempt_result": "`./tornado/tcpclient.py:_Connector.future`",
        "inflight_streams": "connector.streams",
        "tls_handshake_result": "SSLIOStream._ssl_connect_future",
    },
    "affected_entrypoints": {
        "connection_api": "`tcpclient.py::TCPClient.connect()`",
        "candidate_completion": "_Connector.on_connect_done",
        "pending_cancel_cleanup": "tornado/tcpclient.py::close_streams",
        "tls_handoff": "tornado/iostream.py:IOStream.start_tls",
    },
}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def task():
    return load_paired_a_task(TASK)


@pytest.fixture(scope="module")
def truth(task):
    return read_json(task.a1.ground_truth_path)


def git(repo, *args):
    return subprocess.run(
        ["git", f"--git-dir={repo}", *args], check=True, capture_output=True, timeout=15,
    ).stdout


def pinned_files(task):
    files = {}
    for record in git(task.repo_bare_path, "ls-tree", "-rz", "--full-tree", BASE).split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            mode, kind, oid = meta.decode("ascii").split()
            assert kind == "blob"
            files[path.decode("utf-8")] = (mode, oid)
    return files


def workspace_files(workspace):
    files = {}
    for path in workspace.rglob("*"):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if stat.S_ISLNK(mode):
            git_mode, content = "120000", os.fsencode(os.readlink(path))
        else:
            assert stat.S_ISREG(mode), path
            git_mode = "100755" if mode & stat.S_IXUSR else "100644"
            content = path.read_bytes()
        oid = hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()
        files[path.relative_to(workspace).as_posix()] = (git_mode, oid)
    return files


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_contains_only_public_files_and_the_exact_pinned_tree(tmp_path, task, part):
    out = tmp_path / part
    export_paired_a_task(TASK, out, part=part)
    prompt = task.a1.prompt_path if part == "A1" else task.a2.prompt_path
    public = {prompt.name, "task_public.json"}
    if part == "A1":
        public |= {task.a1.scenarios_path.name, task.a1.schema_path.name}
    assert {path.name for path in out.iterdir()} == {"workspace", *public}
    assert not any(path.is_symlink() for path in out.iterdir())
    assert not any(path.name == ".git" for path in (out / "workspace").rglob("*"))
    assert workspace_files(out / "workspace") == pinned_files(task)
    assert read_json(out / "task_public.json") == {
        "task_format": "v2_paired_a", "task_id": TASK_ID, "base_commit": BASE,
        "track": part, "part": part, "origin_date": "2026-11-06", "tier": 3,
        "family": "oss_tornado_tcpclient_cancel_leak", "quadrant": "distributed_physical_control",
    }
    markers = {
        "task.json", "repo_bare", task.a1.ground_truth_path.name, task.a1.runner_path.name,
        task.a2.test_patch_path.name, task.a2.ground_truth_patch_path.name, HIDDEN_TEST,
        MERGE, task.provenance["upstream_url"], *task.a2.f2p_tests, *task.a2.p2p_tests,
    }
    for name in public:
        content = (out / name).read_text(encoding="utf-8").casefold()
        assert not any(marker.casefold() in content for marker in markers), name
    assert (out / prompt.name).read_bytes() == prompt.read_bytes()
    if part == "A1":
        spec = _scenario_spec(task)
        assert spec.state_machine.entity == "tcp_connect_attempt"
        assert read_json(out / "a1_schema.json") == _submission_schema(spec)
        assert (out / "a1_scenarios.json").read_bytes() == task.a1.scenarios_path.read_bytes()


def test_a2_prompt_is_symptom_only(task):
    prompt = task.a2.prompt_path.read_text(encoding="utf-8").casefold()
    for symptom in ("tcp", "tls handshake", "cancel", "peer", "open sockets", "file descriptors"):
        assert symptom in prompt
    for spoiler in (
        SOURCE, "tcpclient.py", "tcpclient.connect", "_connector", "on_connect_done",
        "on_future_done", "try_connect", "close_streams", "start_tls", "connect_future",
        "tls_future", "with_timeout", "iostream", "a1_prompt.md", "a1_scenarios.json",
        "a1_schema.json", "a1_submission.json", "#3800", "github.com",
    ):
        assert spoiler.casefold() not in prompt, spoiler


def test_cli_certifies_base_and_repair(task, truth):
    assert task.provenance["merge_commit"] == MERGE
    result = subprocess.run(
        [sys.executable, "-m", "slb.cli", "verify-a-gt", "--task", str(TASK)],
        text=True, capture_output=True, timeout=90,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    cert = json.loads(result.stdout)
    assert (cert["task_id"], cert["base_commit"]) == (TASK_ID, BASE)
    assert all(cert[flag] is True for flag in ("verified", "a1_certified", "a2_certified")), cert
    a1, a2 = cert["a1"], cert["a2"]
    for phase in ("base", "fixed"):
        assert a1[f"{phase}_outcomes"] == {
            name: row[f"{phase}_outcome"] for name, row in truth["scenarios"].items()
        }
    assert len(truth["scenarios"]) == a1["violations"] + a1["non_violations"] == 10
    assert a1["violations"] >= 4 and a1["non_violations"] >= 4
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert set(a2["base_f2p_results"]) == set(task.a2.f2p_tests)
    assert len(task.a2.f2p_tests) >= 4 and len(task.a2.p2p_tests) >= 6
    for row in a2["base_f2p_results"].values():
        assert (row["status"], row["returncode"]) == ("FAIL", 1), row
        assert "1 failed test(s) out of 1" in row["detail"]


@pytest.fixture
def submission(truth):
    machine = truth["state_machine"]
    for group, aliases in GROUP_ALIASES.items():
        assert aliases.keys() == truth[group].keys()
    return {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        **{group: list(aliases.values()) for group, aliases in GROUP_ALIASES.items()},
        "reconstructed_state_machine": {
            "entity": machine["entity"],
            "states": list(machine["required_states"]),
            "transitions": [edge.copy() for edge in machine["required_transitions"]],
            "broken_invariant": machine["broken_invariant"],
        },
    }


def grade_a1(tmp_path, submission):
    path = tmp_path / "a1_submission.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    report = grade_paired_a1(TASK, path)
    assert (report["task_id"], report["track"]) == (TASK_ID, "A1")
    return report


def test_a1_accepts_as_is_reconstruction_with_qualified_aliases(tmp_path, submission):
    report = grade_a1(tmp_path, submission)
    assert report["verdict"] == "PASS", report
    assert report["state_machine_breakdown"]["matched"] is True
    assert report["counterexample"] is None


@pytest.mark.parametrize("phase", ["tcp_ready", "tls_ready"])
@pytest.mark.parametrize("mutation", ["omit_edge", "mark_healthy"])
def test_a1_rejects_wrong_completed_cancellation_edge(tmp_path, submission, phase, mutation):
    edges = submission["reconstructed_state_machine"]["transitions"]
    edge = next(row for row in edges if row["from_state"] == phase and row["event"] == "caller_cancels")
    assert (edge["to_state"], edge["status"]) == ("cancelled_open", "present_buggy")
    if mutation == "omit_edge":
        edges.remove(edge)
    else:
        edge.update(to_state="cancelled_closed", status="present_healthy")
    report = grade_a1(tmp_path, submission)
    assert report["verdict"] == "FAIL", report
    example = report["counterexample"]
    assert example["kind"] == "state_machine_mismatch"
    assert example["missing_transitions"] == [[phase, "caller_cancels", "cancelled_open", "present_buggy"]]
    if mutation == "mark_healthy":
        assert example["forbidden_transitions_present"] == [
            [phase, "caller_cancels", "cancelled_closed", "present_healthy"],
        ]


def test_a1_rejects_repaired_behavior_as_an_as_is_prediction(tmp_path, submission, truth):
    submission["scenario_predictions"] = {
        sid: {"observed_outcome": row["fixed_outcome"], "violates_contract": False}
        for sid, row in truth["scenarios"].items()
    }
    report = grade_a1(tmp_path, submission)
    assert report["verdict"] == "FAIL", report
    example = report["counterexample"]
    assert example["kind"] == "scenario_mismatch"
    assert truth["scenarios"][example["scenario_id"]]["violates_contract"] is True
    assert example["matches"] == {"observed_outcome": False, "violates_contract": False}


@pytest.mark.parametrize("group", GROUP_ALIASES)
def test_a1_rejects_missing_symbol_group(tmp_path, submission, group):
    removed = next(iter(GROUP_ALIASES[group]))
    submission[group].remove(GROUP_ALIASES[group][removed])
    report = grade_a1(tmp_path, submission)
    assert report["verdict"] == "FAIL", report
    assert report["counterexample"] == {
        "kind": "missing_equivalence_group", "section": group, "group_id": removed,
    }


def test_a2_accepts_source_only_reference_repair(task):
    report = grade_paired_a2(TASK, task.a2.ground_truth_patch_path)
    assert (report["task_id"], report["track"], report["verdict"]) == (TASK_ID, "A2", "PASS"), report
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    assert report["stats"]["candidate_files_touched"] == [SOURCE]
    assert report["stats"]["base_commit"] == BASE
    for gate in ("f2p", "p2p"):
        count = len(getattr(task.a2, f"{gate}_tests"))
        assert report["stats"][f"{gate}_total"] == report["stats"][f"{gate}_passed"] == count
        assert f"A2_{gate.upper()}({count}/{count})" in report["coverage"]


def test_a2_rejects_tcp_only_repair(tmp_path, task):
    # Keeping just the first upstream hunk leaves the TLS regressions failing.
    patch = task.a2.ground_truth_patch_path.read_text(encoding="utf-8")
    hunks = re.split(r"(?=^@@ -)", patch, flags=re.MULTILINE)
    assert len(hunks) == 3  # Header, TCP hunk, TLS hunk.
    candidate = tmp_path / "tcp_only.patch"
    candidate.write_text("".join(hunks[:2]), encoding="utf-8")
    report = grade_paired_a2(TASK, candidate)
    assert report["verdict"] == "FAIL" and report["error_kind"] == "A2_F2P_FAIL", report
    example = report["counterexample"]
    assert (example["failed_suite"], example["returncode"]) == ("f2p", 1)
    failures = re.findall(r"^FAILED (\S+)", example["stdout_tail"], re.MULTILINE)
    assert set(failures) == {name for name in task.a2.f2p_tests if "::test_tls_" in name}


def test_a2_rejects_empty_patch(tmp_path):
    candidate = tmp_path / "empty.patch"
    candidate.write_bytes(b"")
    report = grade_paired_a2(TASK, candidate)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", "EMPTY_CANDIDATE_PATCH"), report


@pytest.mark.parametrize("path", [HIDDEN_TEST, "tests/test_other.py"])
def test_a2_rejects_protected_test_file_patch(tmp_path, task, path):
    candidate = tmp_path / "edits_tests.patch"
    candidate.write_text(
        task.a2.ground_truth_patch_path.read_text(encoding="utf-8") +
        f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
        "@@ -0,0 +1 @@\n+def test_fake(): pass\n",
        encoding="utf-8",
    )
    report = grade_paired_a2(TASK, candidate)
    assert (report["verdict"], report["error_kind"]) == ("INVALID", "INVALID_CANDIDATE_PATCH"), report
    assert path in report["error_message"], report
