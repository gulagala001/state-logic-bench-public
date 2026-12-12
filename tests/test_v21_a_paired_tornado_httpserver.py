"""Certify the Tornado pair without contacting upstream or running a model."""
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


TASK_ID = "a21_oss_tornado_httpserver_header_idle_timeout"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
BASE = "259a03a47cd4b7cc0aa10c13090d7ebcd3e56f8a"
MERGE = "37fdac755d74f03b2ffa6284a964db6361145e4b"
PRODUCTION_FILES = {"tornado/http1connection.py", "tornado/httpserver.py"}
HIDDEN_TEST = "tests/test_slb_httpserver_header_idle_timeout.py"
ALIASES = {
    "state_carriers": {
        "server_connection_parameters": "`tornado/httpserver.py::HTTPServer.conn_params`",
        "header_timeout": "tornado.http1connection.HTTP1ConnectionParameters.header_timeout",
        "pending_header_read": "./tornado/http1connection.py:header_future",
        "incoming_byte_buffer": "iostream.BaseIOStream._read_buffer",
        "body_timeout": "_body_timeout",
        "disconnect_on_finish": "http1connection.py::HTTP1Connection._disconnect_on_finish",
        "response_write_completion": "HTTP1Connection._finish_future",
    },
    "affected_entrypoints": {
        "server_configuration": "`tornado/httpserver.py::HTTPServer.initialize()`",
        "incoming_stream": "httpserver.HTTPServer.handle_stream",
        "connection_parameters_constructor": "HTTP1ConnectionParameters()",
        "server_request_loop": "tornado.http1connection.HTTP1ServerConnection._server_request_loop",
        "message_read_entrypoint": "HTTP1Connection.read_response",
        "read_and_parse_headers": "./tornado/http1connection.py:HTTP1Connection._read_message_inner",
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
    assert PRODUCTION_FILES <= tree.keys()
    assert HIDDEN_TEST not in tree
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


def test_shallow_repository_and_patch_scope(metadata):
    assert metadata["base_commit"] == BASE
    assert (metadata["origin_date"], metadata["family"], metadata["tier"], metadata["quadrant"]) == (
        "2026-11-16", "oss_tornado_httpserver_header_idle_timeout", 3, "client_interaction",
    )
    assert metadata["provenance"] == {
        "kind": "real_oss_pr", "upstream_repo": "tornadoweb/tornado", "upstream_pr": 3892,
        "upstream_url": "https://github.com/tornadoweb/tornado/pull/3892",
        "merge_commit": MERGE, "license": "Apache-2.0",
    }
    assert git("rev-parse", "HEAD", "--is-bare-repository", "--is-shallow-repository").splitlines() == [
        BASE.encode(), b"true", b"true",
    ]
    assert git("rev-list", "--all") == f"{BASE}\n".encode()
    assert git("remote") == b""
    assert not (TASK / "repo_bare" / "objects" / "info" / "alternates").exists()
    assert b"Apache License\n" in git("show", "HEAD:LICENSE")
    git("fsck", "--full", "--no-dangling")
    for key, paths in (("ground_truth_patch_path", PRODUCTION_FILES), ("test_patch_path", {HIDDEN_TEST})):
        patch = (TASK / metadata["a2"][key]).read_text(encoding="utf-8")
        headers = re.findall(r"^diff --git a/(\S+) b/(\S+)$", patch, re.M)
        assert sorted(headers) == sorted((path, path) for path in paths)
        if key == "test_patch_path":
            assert "\nnew file mode 100644\n--- /dev/null\n" in patch


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_only_public_assets_and_exact_pinned_tree(tmp_path, metadata, truth, pinned_tree, part):
    out = tmp_path / part
    export_paired_a_task(TASK, out, part=part)
    prompt_name = f"{part.lower()}_prompt.md"
    public_files = {prompt_name, "task_public.json"}
    if part == "A1":
        public_files |= {"a1_scenarios.json", "a1_schema.json"}
    assert {path.name for path in out.iterdir()} == public_files | {"workspace"}
    assert workspace_tree(out / "workspace") == pinned_tree
    assert read_json(out / "task_public.json") == {
        "task_format": "v2_paired_a", "task_id": TASK_ID, "base_commit": BASE,
        "track": part, "part": part,
        **{key: metadata[key] for key in ("origin_date", "family", "tier", "quadrant")},
    }
    private_markers = {
        "task.json", "repo_bare", "a1_ground_truth.json", "a1_runner.py",
        "ground_truth.patch", "test.patch", HIDDEN_TEST, Path(HIDDEN_TEST).name,
        MERGE, metadata["provenance"]["upstream_url"],
        *metadata["a2"]["f2p_tests"], *metadata["a2"]["p2p_tests"],
        '"base_outcome"', '"fixed_outcome"', '"required_transitions"', '"forbidden_transitions"',
    }
    if part == "A2":
        private_markers |= {"a1_scenarios.json", "a1_schema.json", "a1_submission.json"}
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
        spec = scenarios["state_machine_spec"]
        assert set(spec) == {"entity", "state_vocabulary", "event_vocabulary", "invariant_vocabulary"}
        assert spec["entity"] == truth["state_machine"]["entity"] == "http1_server_connection"
        assert "reconstructed_state_machine" in read_json(out / "a1_schema.json")["required"]


def test_a2_prompt_does_not_name_internals_or_give_a_recipe():
    prompt = (TASK / "a2_prompt.md").read_text(encoding="utf-8")
    # Only the two public constructors and the two caller options are code identifiers.
    assert set(re.findall(r"`([^`]+)`", prompt)) == {
        "HTTPServer", "HTTP1ConnectionParameters", "header_timeout", "idle_connection_timeout",
    }
    prose = re.sub(r"`[^`]+`", "", prompt).casefold()
    for symptom in ("keep-alive", "first byte", "fragment", "body", "60 seconds", "one-hour", "omitted"):
        assert symptom in prose
    for spoiler in (
        "http1connection", "tornado/", "tornado.", "iostream", "delegate", "read_until",
        "with_timeout", "read_response", "handle_stream", "initialize", "conn_params",
        "peek", "lookahead", "regex", "read buffer", "zero-width", "github.com", "3892",
    ):
        assert spoiler not in prose, spoiler
    assert not re.search(r"\b\w+\.py\b|\b\w+\(\)|\b_\w+|\b\w+_\w+", prose)


def test_a1_truth_requires_only_requested_state_changes(truth):
    machine = truth["state_machine"]
    assert machine["required_transitions"]
    assert all(row["from_state"] != row["to_state"] for row in machine["required_transitions"])
    assert {node for row in machine["required_transitions"] for node in (row["from_state"], row["to_state"])} == (
        set(machine["required_states"])
    )
    assert not any(row in machine["forbidden_transitions"] for row in machine["required_transitions"])


def test_verify_a_gt_cli_certifies_both_parts(metadata, truth):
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
    assert a1["violations"] == sum(row["violates_contract"] for row in cases.values()) == 4
    assert a1["non_violations"] == len(cases) - a1["violations"] == 6
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    assert len(a2["base_f2p_results"]) == 8 and len(metadata["a2"]["p2p_tests"]) == 5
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
def test_a1_rejects_incorrect_edges_even_with_correct_predictions(tmp_path, submission, mutation):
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


def test_a1_rejects_wrong_invariant(tmp_path, submission):
    submission["reconstructed_state_machine"]["broken_invariant"] = "BODY_HAS_SEPARATE_BUDGET"
    example = grade_a1(tmp_path, submission, "FAIL")["counterexample"]
    assert example["kind"] == "state_machine_mismatch" and not example["invariant_matched"]


def test_a1_rejects_missing_state(tmp_path, submission):
    submission["reconstructed_state_machine"]["states"].remove("BODY_PENDING")
    example = grade_a1(tmp_path, submission, "FAIL")["counterexample"]
    assert example["kind"] == "state_machine_mismatch" and example["missing_states"] == ["BODY_PENDING"]


@pytest.mark.parametrize("section", list(ALIASES))
def test_a1_rejects_inexact_symbol_group(tmp_path, submission, section):
    group = next(iter(ALIASES[section]))
    submission[section].remove(ALIASES[section][group])
    # Dot-segment prefixes are accepted by design; substring/suffix mutations must fail.
    submission[section].append(ALIASES[section][group].strip("`").removesuffix("()") + "_wrong")
    report = grade_a1(tmp_path, submission, "FAIL")
    assert report["counterexample"] == {
        "kind": "missing_equivalence_group", "section": section, "group_id": group,
    }


def test_a2_rejects_empty_patch(tmp_path):
    candidate = tmp_path / "empty.patch"
    candidate.write_bytes(b"")
    report = grade_paired_a2(TASK, candidate)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", "EMPTY_CANDIDATE_PATCH"), report
    assert report["official_eligible"] is False  # Host-local, not an official run.


@pytest.mark.parametrize("target", [HIDDEN_TEST, "pyproject.toml"])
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
