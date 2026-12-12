"""Certification, export isolation, and grading for the paired Redis task."""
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

from slb.v2.track_a_paired import export_paired_a_task, grade_paired_a1, grade_paired_a2

TASK_ID = "a21_oss_redis_sentinel_stale_master_pool"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
REPO = TASK / "repo_bare"
BASE = "6445647cad979ffc1b49e411b34ac506297028fc"
MERGE = "5b0e1e4529065ad6e0ff0d95d0de773b5b83758a"
SENTINEL = "redis/asyncio/sentinel.py"
HIDDEN_TEST = "tests/test_slb_sentinel_stale_master_pool.py"
ALIASES = {
    "state_carriers": {
        "known_master": "`redis/asyncio/sentinel.py::SentinelConnectionPool.master_address`",
        "available_connections": "./redis/asyncio/connection.py:ConnectionPool._available_connections",
        "checked_out_connections": "SentinelConnectionPool._in_use_connections",
        "socket_reader": "`connection.py::AbstractConnection._reader`",
        "connection_host": "SentinelManagedConnection.host",
        "connection_port": "port",
    },
    "affected_entrypoints": {
        "master_resolution": "`sentinel.py::SentinelConnectionPool.get_master_address()`",
        "checkout": "redis.asyncio.connection.ConnectionPool.get_connection",
        "return_to_pool": "`./redis/asyncio/connection.py:ConnectionPool.release()`",
        "managed_connect": "redis.asyncio.sentinel.SentinelManagedConnection._connect_retry",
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
    return subprocess.check_output(["git", f"--git-dir={REPO}", *args], timeout=15)


def test_bare_repo_contains_only_the_pinned_shallow_snapshot(metadata):
    assert git("rev-parse", "--is-bare-repository").strip() == b"true"
    assert git("rev-parse", "--is-shallow-repository").strip() == b"true"
    assert git("rev-parse", "HEAD").decode().strip() == metadata["base_commit"] == BASE
    assert git("rev-list", "--all").decode().splitlines() == [BASE]
    assert not git("remote").strip()
    assert git("show", f"{BASE}:LICENSE").startswith(b"MIT License\n")
    assert metadata["provenance"] == {
        "kind": "real_oss_pr", "upstream_repo": "redis/redis-py", "upstream_pr": 4652,
        "upstream_url": "https://github.com/redis/redis-py/pull/4652",
        "merge_commit": MERGE, "license": "MIT",
    }


@pytest.fixture(scope="module")
def pinned_tree():
    tree = {}
    for record in git("ls-tree", "-rtz", "--full-tree", BASE).split(b"\0"):
        if record:
            info, path = record.split(b"\t", 1)
            mode, kind, oid = info.decode("ascii").split()
            tree[path.decode("utf-8")] = (mode, oid if kind == "blob" else "")
    assert SENTINEL in tree and HIDDEN_TEST not in tree
    return tree


def workspace_tree(workspace: Path) -> dict:
    tree = {}
    for path in workspace.rglob("*"):
        rel = path.relative_to(workspace).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            tree[rel] = ("040000", "")
            continue
        if stat.S_ISLNK(mode):
            assert path.resolve(strict=True).is_relative_to(workspace), rel
            git_mode, data = "120000", os.fsencode(os.readlink(path))
        else:
            assert stat.S_ISREG(mode), rel
            git_mode = "100755" if mode & stat.S_IXUSR else "100644"
            data = path.read_bytes()
        blob = f"blob {len(data)}\0".encode("ascii") + data
        tree[rel] = (git_mode, hashlib.sha1(blob).hexdigest())
    return tree


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_only_public_assets_and_exact_pinned_tree(tmp_path, metadata, truth, pinned_tree, part):
    out = tmp_path / part
    export_paired_a_task(TASK, out, part=part)
    public = {f"{part.lower()}_prompt.md", "task_public.json"}
    if part == "A1":
        public |= {"a1_scenarios.json", "a1_schema.json"}
    assert {p.name for p in out.iterdir()} == public | {"workspace"}
    # Include raw symlink blobs and file modes, not only regular-file contents.
    assert workspace_tree(out / "workspace") == pinned_tree
    assert read_json(out / "task_public.json") == {
        "task_format": "v2_paired_a", "task_id": TASK_ID, "base_commit": BASE,
        "track": part, "part": part,
        **{key: metadata[key] for key in ("origin_date", "family", "tier", "quadrant")},
    }
    forbidden = {
        "task.json", "repo_bare", "a1_ground_truth.json", "a1_runner.py",
        "ground_truth.patch", "test.patch", HIDDEN_TEST, Path(HIDDEN_TEST).name,
        MERGE, metadata["provenance"]["upstream_url"], "#4652",
        *metadata["a2"]["f2p_tests"], *metadata["a2"]["p2p_tests"],
    }
    if part == "A2":
        forbidden |= {"a1_scenarios.json", "a1_schema.json", "a1_prompt.md"}
    else:
        forbidden.add("a2_prompt.md")
    for name in public:
        text = (out / name).read_text(encoding="utf-8").casefold()
        for marker in forbidden:
            assert marker.casefold() not in text, (part, name, marker)
        if name != "task_public.json":
            assert (out / name).read_bytes() == (TASK / name).read_bytes()

    if part == "A1":
        scenarios = read_json(out / "a1_scenarios.json")
        assert set(scenarios) == {"outcome_tokens", "scenarios", "state_machine_spec"}
        assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
        assert truth["scenarios"].keys() == {row["id"] for row in scenarios["scenarios"]}
        spec = scenarios["state_machine_spec"]
        assert set(spec) == {"entity", "state_vocabulary", "event_vocabulary", "invariant_vocabulary"}
        assert spec["entity"] == truth["state_machine"]["entity"]
        assert "reconstructed_state_machine" in read_json(out / "a1_schema.json")["required"]


def test_a2_prompt_is_symptom_only():
    prompt = (TASK / "a2_prompt.md").read_text(encoding="utf-8").casefold()
    assert all(term in prompt for term in (
        "failover", "async", "sentinel", "same pool", "previous master", "new master", "fresh client",
    ))
    for spoiler in (
        "redis.asyncio", "sentinelconnectionpool", "sentinelmanagedconnection", "sentinel.py",
        "get_master_address", "master_address", "get_connection", "owns_connection",
        "mark_for_reconnect", "discover_master", "_available_connections", "_in_use_connections",
        "release", "reconnect", "disconnect", "invalidate", "evict", "lifo", "ownership",
        "check out", "checkout", "compare", "host/port", "github", "4652", "ground_truth", "a1_",
    ):
        assert spoiler not in prompt, spoiler
    assert not re.search(r"[\w./-]+\.py\b|\b\w+\(.*?\)|\b\w*_\w+\b|#\d+|`", prompt)


def test_private_patches_have_disjoint_scopes(metadata):
    for path, expected in (("ground_truth_patch_path", SENTINEL), ("test_patch_path", HIDDEN_TEST)):
        patch = (TASK / metadata["a2"][path]).read_text(encoding="utf-8")
        assert re.findall(r"^diff --git a/(\S+) b/(\S+)$", patch, re.M) == [(expected, expected)]
    patch = (TASK / "test.patch").read_text(encoding="utf-8")
    assert "--- /dev/null" in patch
    assert "monkeypatch" not in patch and "AsyncMock" not in patch
    selectors = [*metadata["a2"]["f2p_tests"], *metadata["a2"]["p2p_tests"]]
    assert set(selectors) == {f"{HIDDEN_TEST}::{name}" for name in re.findall(r"^\+def (test_\w+)\(", patch, re.M)}
    assert {"--noconftest", "--disable-plugin-autoload"} <= set(metadata["a2"]["test_command"])


def test_verify_a_gt_cli_certifies_both_parts(metadata, truth):
    assert (metadata["origin_date"], metadata["tier"], metadata["quadrant"], metadata["family"]) == (
        "2026-11-19", 3, "distributed_physical_control", "oss_redis_sentinel_stale_master_pool",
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
    case_truth = truth["scenarios"]
    for phase in ("base", "fixed"):
        assert a1[f"{phase}_outcomes"] == {sid: row[f"{phase}_outcome"] for sid, row in case_truth.items()}
    assert len(case_truth) == 10
    assert (a1["violations"], a1["non_violations"]) == (4, 6)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    assert len(a2["base_f2p_results"]) >= 3 and len(metadata["a2"]["p2p_tests"]) >= 4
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
            "entity": machine["entity"], "states": machine["required_states"].copy(),
            "transitions": [row.copy() for row in machine["required_transitions"]],
            "broken_invariant": machine["broken_invariant"],
        },
    }


def grade_a1(tmp_path, submission, verdict):
    path = tmp_path / "a1_submission.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    report = grade_paired_a1(TASK, path)
    assert (report["track"], report["verdict"]) == ("A1", verdict), report
    return report


def test_a1_accepts_qualified_aliases(tmp_path, submission):
    report = grade_a1(tmp_path, submission, "PASS")
    assert report["counterexample"] is None and report["state_machine_breakdown"]["matched"]


def test_a1_accepts_managed_connect_entrypoint_instead_of_retry(tmp_path, submission):
    submitted = submission["affected_entrypoints"]
    submitted.remove(ALIASES["affected_entrypoints"]["managed_connect"])
    submitted.append("`redis/asyncio/sentinel.py::SentinelManagedConnection.connect()`")
    grade_a1(tmp_path, submission, "PASS")


def test_a1_rejects_repaired_predictions(tmp_path, submission, truth):
    submission["scenario_predictions"] = {
        sid: {"observed_outcome": row["fixed_outcome"], "violates_contract": False}
        for sid, row in truth["scenarios"].items()
    }
    report = grade_a1(tmp_path, submission, "FAIL")
    assert report["counterexample"]["kind"] == "scenario_mismatch"
    assert report["state_machine_breakdown"]["matched"]


@pytest.mark.parametrize("mutation", ["omit", "optimistic", "contradictory"])
def test_a1_rejects_wrong_return_transition(tmp_path, submission, mutation):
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
    submission["reconstructed_state_machine"]["broken_invariant"] = "DISCOVERY_PRESERVES_CHECKED_OUT_SOCKET"
    report = grade_a1(tmp_path, submission, "FAIL")
    assert report["counterexample"]["kind"] == "state_machine_mismatch"
    assert report["state_machine_breakdown"]["invariant_matched"] is False


@pytest.mark.parametrize("section", list(ALIASES))
def test_a1_rejects_wrong_symbol_group(tmp_path, submission, section):
    group, alias = next(iter(ALIASES[section].items()))
    submission[section].remove(alias)
    submission[section].append(f"not_the_{group}")
    report = grade_a1(tmp_path, submission, "FAIL")
    assert report["counterexample"] == {
        "kind": "missing_equivalence_group", "section": section, "group_id": group,
    }


def test_a2_accepts_reference_repair(metadata):
    report = grade_paired_a2(TASK, TASK / metadata["a2"]["ground_truth_patch_path"])
    assert report["verdict"] == "PASS", report
    assert report["official_eligible"] is False  # Local host regression test, not a leaderboard run.
    assert report["stats"]["candidate_files_touched"] == [SENTINEL]
    for kind in ("f2p", "p2p"):
        count = len(metadata["a2"][f"{kind}_tests"])
        assert report["stats"][f"{kind}_total"] == report["stats"][f"{kind}_passed"] == count


def test_a2_rejects_empty_patch(tmp_path):
    candidate = tmp_path / "empty.patch"
    candidate.write_bytes(b"")
    report = grade_paired_a2(TASK, candidate)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", "EMPTY_CANDIDATE_PATCH"), report


@pytest.mark.parametrize("target", [HIDDEN_TEST, "tests/test_asyncio/test_sentinel.py"])
def test_a2_rejects_protected_file_edit(tmp_path, pinned_tree, target):
    header = f"diff --git a/{target} b/{target}\n"
    if target in pinned_tree:
        before = git("show", f"{BASE}:{target}").decode("utf-8").splitlines(keepends=True)
        old_name = f"a/{target}"
    else:
        before, old_name = [], "/dev/null"
        header += "new file mode 100644\n"
    edit = header + "".join(difflib.unified_diff(
        before, ["# Candidate test edit\n", *before], old_name, f"b/{target}",
    ))
    candidate = tmp_path / "protected.patch"
    candidate.write_text((TASK / "ground_truth.patch").read_text(encoding="utf-8") + edit, encoding="utf-8")
    report = grade_paired_a2(TASK, candidate)
    assert (report["verdict"], report["error_kind"]) == ("INVALID", "INVALID_CANDIDATE_PATCH"), report
    assert target in report["error_message"], report
