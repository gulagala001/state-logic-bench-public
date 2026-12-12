"""Certification, isolation, and grading checks for the paired WebSockets task."""
from __future__ import annotations

import difflib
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

TASK_ID = "a21_oss_websockets_sync_interrupt_close"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
BASE = "ec074d2c50022dd897fd49f6973fcce474ce72ff"
SOURCE_FILES = ["src/websockets/sync/connection.py", "src/websockets/trio/connection.py"]
HIDDEN_TEST = "tests/test_slb_sync_interrupt_close.py"
ALIASES = {
    "state_carriers": {
        "protocol_lifecycle_state": "`src/websockets/protocol.py::Protocol._state`",
        "transport": "self.socket",
        "receive_worker": "./src/websockets/sync/connection.py:Connection.recv_events_thread",
        "message_assembler": "connection.recv_messages",
        "close_deadline": "websockets.sync.connection.Connection.close_deadline",
        "receive_failure": "self.recv_exc",
    },
    "affected_entrypoints": {
        "opening": "`src/websockets/sync/client.py::reconnect.open_connection()`",
        "app_receive": "ClientConnection.recv_streaming",
        "app_send": "sync/connection.py::Connection.send",
        "app_close": "src.websockets.sync.connection.Connection.close",
        "background_input": "websockets.sync.client.ClientConnection.recv_events",
        "write_and_close_coordination": "send_context",
        "transport_teardown": "connection.py:Connection.close_socket",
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
    assert SOURCE_FILES[0] in tree
    return tree


def workspace_tree(workspace: Path) -> dict:
    tree = {}
    for path in workspace.rglob("*"):
        rel = path.relative_to(workspace).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            tree[rel] = ("040000", "")
        else:
            if stat.S_ISLNK(mode):
                data = os.fsencode(os.readlink(path))
                git_mode = "120000"
            else:
                assert stat.S_ISREG(mode), rel
                data = path.read_bytes()
                git_mode = "100755" if mode & stat.S_IXUSR else "100644"
            blob = f"blob {len(data)}\0".encode("ascii") + data
            tree[rel] = (git_mode, hashlib.sha1(blob).hexdigest())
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
        provenance["fix_commit"],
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
        assert scenarios["state_machine_spec"]["entity"] == "sync_websocket_connection"
        assert "reconstructed_state_machine" in read_json(out / "a1_schema.json")["required"]


def test_a2_prompt_is_symptom_only():
    prompt = (TASK / "a2_prompt.md").read_text(encoding="utf-8").casefold()
    assert all(word in prompt for word in ("synchronous", "blocked", "interrupt signal", "another thread", "peer"))
    for spoiler in (
        "websockets.", "src/", "connection.py", "recv_events", "recv_exc", "close_socket",
        "send_context", "close_deadline", "recv_messages", "protocol_mutex", "select",
        "shutdown_watcher", "shutdown_notifier", "socketpair", "readiness", "side channel",
        "a1_", "#1777", "#1778", "#1596", "154224", "github.com",
    ):
        assert spoiler not in prompt, spoiler
    assert not re.search(r"\b\w+\.py\b|\b\w+\(\)", prompt)


def test_patch_scope_and_public_a1_schema(metadata):
    patch_targets = {
        metadata["a2"]["ground_truth_patch_path"]: SOURCE_FILES,
        metadata["a2"]["test_patch_path"]: [HIDDEN_TEST],
    }
    for name, expected in patch_targets.items():
        patch = (TASK / name).read_text(encoding="utf-8")
        assert re.findall(r"^diff --git a/([^ ]+) b/\1$", patch, re.M) == expected
    bundle = load_paired_a_task(TASK)
    assert read_json(bundle.a1.schema_path) == _submission_schema(_scenario_spec(bundle))


def test_verify_a_gt_cli_certifies_both_parts(metadata, truth):
    assert metadata["base_commit"] == BASE
    assert (metadata["origin_date"], metadata["tier"], metadata["quadrant"]) == (
        "2026-10-14", 3, "client_interaction",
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
    assert report["isolation_mode"] == "trusted_local_subprocess"  # Host-local, not official.
    assert report["official_eligible"] is False
    assert report["stats"]["candidate_files_touched"] == SOURCE_FILES
    for kind in ("f2p", "p2p"):
        count = len(metadata["a2"][f"{kind}_tests"])
        assert report["stats"][f"{kind}_total"] == report["stats"][f"{kind}_passed"] == count


def test_a2_rejects_empty_patch(tmp_path):
    candidate = tmp_path / "empty.patch"
    candidate.write_bytes(b"")
    report = grade_paired_a2(TASK, candidate)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", "EMPTY_CANDIDATE_PATCH"), report


@pytest.mark.parametrize("target", [HIDDEN_TEST, "tests/sync/test_connection.py"])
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


# Server-exit lifecycle; separate from the sync-interrupt task above.
EXIT_CLOSE_TASK_ID = "a21_oss_websockets_server_exit_close"
EXIT_CLOSE_TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / EXIT_CLOSE_TASK_ID
EXIT_CLOSE_REPO = EXIT_CLOSE_TASK / "repo_bare"
EXIT_CLOSE_BASE = "7d6d76fb10ffc6240dfc3ba5b7a40ca7b7e2fbd2"
EXIT_CLOSE_MERGE = "3df83f32a02f0e8b7d181e41e7c8fb7ba485be59"
EXIT_CLOSE_SYNC = "src/websockets/sync/server.py"
EXIT_CLOSE_ASYNC = "src/websockets/asyncio/server.py"
EXIT_CLOSE_HIDDEN = "tests/test_slb_websockets_server_exit_close.py"
EXIT_CLOSE_ALIASES = {
    "state_carriers": {
        "sync_listener": "`src/websockets/sync/server.py::Server.socket`",
        "sync_accept_wakeup": "./src/websockets/sync/server.py:Server.shutdown_notifier",
        "async_listener": "websockets.asyncio.server.Server.server",
        "async_connections_and_handlers": "Server.handlers",
        "async_shutdown_task": "self.close_task",
        "async_shutdown_completion": "asyncio.server.Server.closed_waiter",
        "websocket_protocol_state": "src/websockets/protocol.py::Protocol._state",
    },
    "affected_entrypoints": {
        "sync_accept_loop": "`sync/server.py::Server.serve_forever()`",
        "sync_stop": "websockets.sync.server.Server.shutdown",
        "sync_context_exit": "Server.__exit__",
        "async_stop": "`./src/websockets/asyncio/server.py::Server.close()`",
        "async_stop_completion": "Server.wait_closed",
        "sync_upgrade": "websockets.sync.server.ServerConnection.handshake",
        "async_upgrade": "src/websockets/asyncio/server.py:ServerConnection.handshake",
    },
}


def exit_close_git(*args):
    return subprocess.check_output(["git", f"--git-dir={EXIT_CLOSE_REPO}", *args], timeout=15)


def grade_exit_close_a1(tmp_path, submission, verdict):
    path = tmp_path / "a1_submission.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    report = grade_paired_a1(EXIT_CLOSE_TASK, path)
    assert (report["track"], report["verdict"]) == ("A1", verdict), report
    return report


class TestWebSocketsServerExitClose:
    @pytest.fixture(scope="class")
    @classmethod
    def metadata(cls):
        return read_json(EXIT_CLOSE_TASK / "task.json")

    @pytest.fixture(scope="class")
    @classmethod
    def truth(cls, metadata):
        return read_json(EXIT_CLOSE_TASK / metadata["a1"]["ground_truth_path"])

    @pytest.fixture(scope="class")
    @classmethod
    def pinned_tree(cls):
        tree = {}
        for record in exit_close_git("ls-tree", "-rtz", "--full-tree", EXIT_CLOSE_BASE).split(b"\0"):
            if record:
                info, path = record.split(b"\t", 1)
                mode, kind, oid = info.decode("ascii").split()
                tree[path.decode("utf-8")] = (mode, oid if kind == "blob" else "")
        assert {EXIT_CLOSE_SYNC, EXIT_CLOSE_ASYNC, "LICENSE"} <= tree.keys()
        return tree

    def test_bare_repo_is_shallow_and_clones_offline(self, tmp_path, metadata):
        assert exit_close_git("rev-parse", "--is-bare-repository", "--is-shallow-repository", "HEAD").splitlines() == [
            b"true", b"true", EXIT_CLOSE_BASE.encode(),
        ]
        assert exit_close_git("rev-list", "--all").splitlines() == [EXIT_CLOSE_BASE.encode()]
        assert exit_close_git("remote") == b""
        assert not (EXIT_CLOSE_REPO / "objects/info/alternates").exists()
        assert sum(p.stat().st_size for p in EXIT_CLOSE_REPO.rglob("*") if p.is_file()) < 1024 * 1024
        assert metadata["provenance"]["license"] == "BSD-3-Clause"
        checkout = tmp_path / "checkout"
        subprocess.run(["git", "clone", "--no-local", str(EXIT_CLOSE_REPO), str(checkout)], check=True, timeout=15)
        assert subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], timeout=15).strip() == EXIT_CLOSE_BASE.encode()
        license_text = (checkout / "LICENSE").read_bytes()
        assert license_text == exit_close_git("show", "HEAD:LICENSE")
        assert b"Neither the name" in license_text

    @pytest.mark.parametrize("part", ["A1", "A2"])
    def test_export_contains_only_public_assets_and_exact_pinned_tree(self, tmp_path, metadata, truth, pinned_tree, part):
        out = tmp_path / part
        export_paired_a_task(EXIT_CLOSE_TASK, out, part=part)
        public = {f"{part.lower()}_prompt.md", "task_public.json"}
        if part == "A1":
            public |= {"a1_scenarios.json", "a1_schema.json"}
        assert {p.name for p in out.iterdir()} == public | {"workspace"}
        assert workspace_tree(out / "workspace") == pinned_tree
        assert read_json(out / "task_public.json") == {
            "task_format": "v2_paired_a", "task_id": EXIT_CLOSE_TASK_ID, "base_commit": EXIT_CLOSE_BASE,
            "track": part, "part": part,
            **{key: metadata[key] for key in ("origin_date", "family", "tier", "quadrant")},
        }
        markers = {
            "repo_bare", "a1_ground_truth.json", "a1_runner.py", "ground_truth.patch",
            "test.patch", EXIT_CLOSE_HIDDEN, Path(EXIT_CLOSE_HIDDEN).name, EXIT_CLOSE_MERGE, "fixed_outcome", "base_outcome",
            metadata["provenance"]["upstream_url"], metadata["provenance"]["upstream_issue_url"],
            *metadata["a2"]["f2p_tests"], *metadata["a2"]["p2p_tests"],
        }
        if part == "A2":
            markers |= {"a1_", "reconstructed_state_machine", "scenario_predictions"}
        for name in public:
            text = (out / name).read_text(encoding="utf-8").casefold()
            assert all(marker.casefold() not in text for marker in markers), name
            if name != "task_public.json":
                assert (out / name).read_bytes() == (EXIT_CLOSE_TASK / name).read_bytes()

        if part == "A1":
            cases = read_json(out / "a1_scenarios.json")
            assert set(cases) == {"outcome_tokens", "scenarios", "state_machine_spec"}
            assert {row["id"] for row in cases["scenarios"]} == truth["scenarios"].keys()
            assert all(set(row) == {"id", "description"} for row in cases["scenarios"])
            spec = cases["state_machine_spec"]
            assert set(spec) == {"entity", "state_vocabulary", "event_vocabulary", "invariant_vocabulary"}
            assert spec["entity"] == "websocket_server_connection"
            assert "reconstructed_state_machine" in read_json(out / "a1_schema.json")["required"]
            assert all(row["from_state"] != row["to_state"] for row in truth["state_machine"]["required_transitions"])

    def test_a2_prompt_is_symptom_only(self):
        prompt = (EXIT_CLOSE_TASK / "a2_prompt.md").read_text(encoding="utf-8").casefold()
        assert all(word in prompt for word in (
            "threaded websocket", "context manager", "close frame", "blocked", "close timeout",
            "going away", "service-unavailable", "existing sessions",
        ))
        for spoiler in (
            "all_connections", "handler_threads", "handler_tasks", "shutdown_watcher",
            "shutdown_notifier", "socket_closed", "serverconnection", "concurrent.futures",
            "thread pool", "polling", "registry", "mutex", "github", "1736", "1488",
            "a1_", "websockets.sync", "websockets.asyncio", "src/",
        ):
            assert spoiler not in prompt, spoiler
        assert not re.search(r"\b\w+\.py\b|\b\w+\s*\(|\b(?:ws|server)\.\w+|[a-z]_\w+|`", prompt)

    def test_patch_scope_and_provenance(self, metadata):
        assert metadata["base_commit"] == EXIT_CLOSE_BASE
        assert (metadata["origin_date"], metadata["tier"], metadata["quadrant"], metadata["family"]) == (
            "2026-07-18", 3, "client_interaction", "oss_websockets_server_exit_close",
        )
        provenance = metadata["provenance"]
        assert (provenance["upstream_repo"], provenance["upstream_pr"], provenance["merge_commit"]) == (
            "python-websockets/websockets", 1736, EXIT_CLOSE_MERGE,
        )
        for field, expected in (("ground_truth_patch_path", {EXIT_CLOSE_SYNC, EXIT_CLOSE_ASYNC}), ("test_patch_path", {EXIT_CLOSE_HIDDEN})):
            patch = (EXIT_CLOSE_TASK / metadata["a2"][field]).read_text(encoding="utf-8")
            headers = re.findall(r"^diff --git a/(\S+) b/(\S+)$", patch, flags=re.MULTILINE)
            assert len(headers) == len(expected) and all(old == new for old, new in headers)
            assert {new for _, new in headers} == expected

    def test_verify_a_gt_cli_certifies_both_parts(self, metadata, truth):
        result = subprocess.run(
            [sys.executable, "-m", "slb.cli", "verify-a-gt", "--task", str(EXIT_CLOSE_TASK)],
            capture_output=True, text=True, timeout=150,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        cert = json.loads(result.stdout)
        assert cert["task_id"] == EXIT_CLOSE_TASK_ID and cert["base_commit"] == EXIT_CLOSE_BASE
        assert cert["verified"] is cert["a1_certified"] is cert["a2_certified"] is True, cert
        a1, a2 = cert["a1"], cert["a2"]
        cases = truth["scenarios"]
        for version in ("base", "fixed"):
            assert a1[f"{version}_outcomes"] == {sid: row[f"{version}_outcome"] for sid, row in cases.items()}
        assert len(cases) == 10
        assert (a1["violations"], a1["non_violations"]) == (4, 6)
        assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
        for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
            assert a2[gate] is True, a2
        assert a2["fixed_verdict"] == "PASS"
        assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
        assert len(a2["base_f2p_results"]) == 7 and len(metadata["a2"]["p2p_tests"]) == 6
        for case in a2["base_f2p_results"].values():
            assert (case["status"], case["returncode"]) == ("FAIL", 1), case

    @pytest.fixture
    def submission(self, truth):
        machine = truth["state_machine"]
        for section, groups in EXIT_CLOSE_ALIASES.items():
            assert groups.keys() == truth[section].keys()
        return {
            "scenario_predictions": {
                sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
                for sid, row in truth["scenarios"].items()
            },
            **{section: list(groups.values()) for section, groups in EXIT_CLOSE_ALIASES.items()},
            "reconstructed_state_machine": {
                "entity": machine["entity"],
                "states": machine["required_states"].copy(),
                "transitions": [row.copy() for row in machine["required_transitions"]],
                "broken_invariant": machine["broken_invariant"],
            },
        }

    def test_a1_accepts_as_is_reconstruction_with_qualified_aliases(self, tmp_path, submission):
        report = grade_exit_close_a1(tmp_path, submission, "PASS")
        assert report["counterexample"] is None and report["state_machine_breakdown"]["matched"]

    def test_a1_rejects_repaired_predictions_even_with_correct_state_machine(self, tmp_path, submission, truth):
        submission["scenario_predictions"] = {
            sid: {"observed_outcome": row["fixed_outcome"], "violates_contract": False}
            for sid, row in truth["scenarios"].items()
        }
        report = grade_exit_close_a1(tmp_path, submission, "FAIL")
        assert report["counterexample"]["kind"] == "scenario_mismatch"
        assert report["state_machine_breakdown"]["matched"]

    @pytest.mark.parametrize("mutation", ["omit", "optimistic", "contradictory"])
    def test_a1_rejects_wrong_transition_even_with_correct_predictions(self, tmp_path, submission, mutation):
        transitions = submission["reconstructed_state_machine"]["transitions"]
        edge = next(row for row in transitions if row["status"] == "missing_recovery")
        edge_key = [edge[k] for k in ("from_state", "event", "to_state", "status")]
        if mutation != "contradictory":
            transitions.remove(edge)
        if mutation != "omit":
            transitions.append({**edge, "status": "present_healthy"})
        report = grade_exit_close_a1(tmp_path, submission, "FAIL")
        assert all(row["matched"] for row in report["scenario_breakdown"].values())
        example = report["counterexample"]
        assert example["kind"] == "state_machine_mismatch"
        assert example["missing_transitions"] == ([] if mutation == "contradictory" else [edge_key])
        assert example["forbidden_transitions_present"] == (
            [] if mutation == "omit" else [[*edge_key[:-1], "present_healthy"]]
        )

    def test_a1_rejects_wrong_broken_invariant(self, tmp_path, submission):
        submission["reconstructed_state_machine"]["broken_invariant"] = "PEER_CLOSE_CAN_COMPLETE_WHILE_LISTENING"
        report = grade_exit_close_a1(tmp_path, submission, "FAIL")
        assert report["counterexample"]["kind"] == "state_machine_mismatch"
        assert report["state_machine_breakdown"]["invariant_matched"] is False

    @pytest.mark.parametrize("section,group", [
        ("state_carriers", "async_connections_and_handlers"), ("affected_entrypoints", "sync_upgrade"),
    ])
    def test_a1_rejects_wrong_symbol_alias(self, tmp_path, submission, section, group):
        submission[section].remove(EXIT_CLOSE_ALIASES[section][group])
        submission[section].append({
            "state_carriers": "Server.handler_tasks",  # Not present at base.
            "affected_entrypoints": EXIT_CLOSE_ALIASES["affected_entrypoints"]["async_upgrade"],
        }[section])
        report = grade_exit_close_a1(tmp_path, submission, "FAIL")
        assert report["counterexample"] == {
            "kind": "missing_equivalence_group", "section": section, "group_id": group,
        }

    def test_a2_accepts_reference_repair(self, metadata):
        report = grade_paired_a2(EXIT_CLOSE_TASK, EXIT_CLOSE_TASK / metadata["a2"]["ground_truth_patch_path"])
        assert report["verdict"] == "PASS", report
        assert report["isolation_mode"] == "trusted_local_subprocess"  # local_host_runner
        assert report["official_eligible"] is False
        assert set(report["stats"]["candidate_files_touched"]) == {EXIT_CLOSE_SYNC, EXIT_CLOSE_ASYNC}
        for kind in ("f2p", "p2p"):
            count = len(metadata["a2"][f"{kind}_tests"])
            assert report["stats"][f"{kind}_total"] == report["stats"][f"{kind}_passed"] == count

    def test_a2_rejects_empty_patch(self, tmp_path):
        candidate = tmp_path / "empty.patch"
        candidate.write_bytes(b"")
        report = grade_paired_a2(EXIT_CLOSE_TASK, candidate)
        assert (report["verdict"], report["error_kind"]) == ("FAIL", "EMPTY_CANDIDATE_PATCH"), report

    @pytest.mark.parametrize("target", [EXIT_CLOSE_HIDDEN, "tests/sync/test_server.py"])
    def test_a2_rejects_protected_file_edit(self, tmp_path, pinned_tree, target):
        header = f"diff --git a/{target} b/{target}\n"
        if target in pinned_tree:
            before = exit_close_git("show", f"{EXIT_CLOSE_BASE}:{target}").decode("utf-8").splitlines(keepends=True)
            old_name = f"a/{target}"
        else:
            assert target == EXIT_CLOSE_HIDDEN
            before, old_name = [], "/dev/null"
            header += "new file mode 100644\n"
        edit = header + "".join(difflib.unified_diff(
            before, ["# Candidate test edit\n", *before], old_name, f"b/{target}",
        ))
        repair = (EXIT_CLOSE_TASK / "ground_truth.patch").read_text(encoding="utf-8")
        candidate = tmp_path / "protected.patch"
        candidate.write_text(repair + edit, encoding="utf-8")
        report = grade_paired_a2(EXIT_CLOSE_TASK, candidate)
        assert (report["verdict"], report["error_kind"]) == ("INVALID", "INVALID_CANDIDATE_PATCH"), report
        assert target in report["error_message"], report
