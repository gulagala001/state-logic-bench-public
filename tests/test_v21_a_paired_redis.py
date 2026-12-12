"""Release checks for the v2.1 redis-py paired task."""

from __future__ import annotations

import copy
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
TASK_ID = "a21_oss_redis_async_discard_close"
TASK = ROOT / "examples" / "tasks_v2_1" / TASK_ID
GROUPS = ("state_carriers", "affected_entrypoints")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def metadata():
    return _read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth():
    return _read_json(TASK / "a1_ground_truth.json")


def test_redis_preserves_the_authentic_baseline(metadata, truth):
    assert metadata["task_id"] == TASK_ID
    assert metadata["family"] == "oss_redis_async_discard_close"
    assert metadata["origin_date"] == "2026-11-20"
    assert metadata["tier"] == 3
    assert metadata["quadrant"] == "distributed_physical_control"
    repo = TASK / "repo_bare"
    assert (repo / "refs" / ".gitkeep").is_file()
    assert not repo.is_symlink()
    assert not any(path.is_symlink() for path in repo.rglob("*"))
    for name in ("ground_truth.patch", "test.patch", "a1_runner.py", "a2_prompt.md"):
        p = TASK / name
        assert p.is_file() and not p.is_symlink(), name

    bundle = paired.load_paired_a_task(TASK)
    spec = paired._scenario_spec(bundle)
    assert _read_json(bundle.a1.schema_path) == paired._submission_schema(spec)
    prompt = bundle.a1.prompt_path.read_text(encoding="utf-8")
    assert "`reconstructed_state_machine`" in prompt
    for edge in truth["state_machine"]["required_transitions"]:
        assert f"`{edge['event']}`" in prompt
        assert edge["from_state"] != edge["to_state"], edge


@pytest.fixture(scope="module")
def pinned_tree(metadata):
    tree = subprocess.run(
        ["git", f"--git-dir={TASK / 'repo_bare'}", "ls-tree", "-rtz", metadata["base_commit"]],
        check=True, capture_output=True, timeout=20,
    ).stdout
    entries = {}
    for record in tree.split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            mode, kind, oid = meta.decode("ascii").split()
            assert kind in {"blob", "tree"}
            entries[path.decode("utf-8")] = (mode, oid if kind == "blob" else "")
    return entries


def _workspace_tree(workspace: Path) -> dict[str, tuple[str, str]]:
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
            git_mode, data = ("100755" if mode & stat.S_IXUSR else "100644"), path.read_bytes()
        blob = f"blob {len(data)}\0".encode("ascii") + data
        entries[rel] = (git_mode, hashlib.sha1(blob).hexdigest())
    return entries


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_redis_exports_only_public_assets_and_the_exact_pinned_tree(tmp_path, metadata, pinned_tree, part):
    out = tmp_path / part.lower()
    paired.export_paired_a_task(TASK, out, part=part)
    prompt_name = f"{part.lower()}_prompt.md"
    expected = {"workspace", "task_public.json", prompt_name}
    if part == "A1":
        expected |= {"a1_scenarios.json", "a1_schema.json"}
    assert {path.name for path in out.iterdir()} == expected
    assert not any(path.is_symlink() for path in out.iterdir())
    assert _workspace_tree(out / "workspace") == pinned_tree
    assert _read_json(out / "task_public.json") == {
        **{k: metadata[k] for k in ("task_format", "task_id", "base_commit", "origin_date", "family", "tier", "quadrant")},
        "part": part,
        "track": part,
    }
    if part == "A1":
        scenarios = _read_json(out / "a1_scenarios.json")
        assert scenarios == _read_json(TASK / "a1_scenarios.json")
        assert set(scenarios) == {"outcome_tokens", "scenarios", "state_machine_spec"}
        assert len(scenarios["scenarios"]) == 10
        assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
        spec = scenarios["state_machine_spec"]
        assert set(spec) == {"entity", "state_vocabulary", "event_vocabulary", "invariant_vocabulary"}
        assert spec["entity"] == "async_redis_connection_lifecycle"
        assert _read_json(out / "a1_schema.json") == _read_json(TASK / "a1_schema.json")
    else:
        prompt = (out / prompt_name).read_text(encoding="utf-8")
        assert prompt == (TASK / prompt_name).read_text(encoding="utf-8")
        # User-visible AUTH and AuthenticationError are fine; internal symbols,
        # source locations, upstream identity, and implementation recipes are not.
        for spoiler in (
            "redis/asyncio/", "disconnect_if_needed", "_aclose_all", "_transaction_connection",
            "nodes_cache", "startup_nodes", "nowait", "return_exceptions", "wait_closed",
            "4670", metadata["provenance"]["merge_commit"],
        ):
            assert spoiler not in prompt, spoiler


@pytest.fixture
def submission(truth):
    machine = truth["state_machine"]
    return {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        # Exercise accepted aliases rather than just using the certifier's first choice.
        **{name: [aliases[-1] for aliases in truth[name].values()] for name in GROUPS},
        "reconstructed_state_machine": {
            "entity": machine["entity"],
            "states": machine["required_states"],
            "transitions": copy.deepcopy(machine["required_transitions"]),
            "broken_invariant": machine["broken_invariant"],
        },
    }


def _grade_a1(tmp_path, submission):
    candidate = tmp_path / "a1_submission.json"
    candidate.write_text(json.dumps(submission), encoding="utf-8")
    return paired.grade_paired_a1(TASK, candidate)


def test_redis_a1_accepts_the_pinned_state_machine(tmp_path, submission):
    report = _grade_a1(tmp_path, submission)
    assert report["verdict"] == "PASS", report
    assert "A1_CERTIFIED(pos=7,neg=3,unknown_excluded=0,sm_reconstructed=true)" in report["coverage"]
    assert report["state_machine_breakdown"] == {
        "missing_states": [], "missing_transitions": [], "forbidden_transitions_present": [],
        "invariant_matched": True, "matched": True,
    }



def test_redis_a1_requires_a_state_machine_even_with_correct_predictions(tmp_path, submission):
    del submission["reconstructed_state_machine"]
    report = _grade_a1(tmp_path, submission)
    assert report["verdict"] == "INVALID", report
    assert "reconstructed_state_machine" in report["error_message"]


@pytest.mark.parametrize(("source", "event", "buggy_dest", "recovery_dest"), [
    ("DISCARD_PENDING", "discard_socket", "DETACHED_AWAITING_CLOSE", "DISCONNECTED"),
    ("TOPOLOGY_CLOSE_FAILED", "continue_cluster_cleanup", "CLEANUP_ABORTED_SEED_OPEN", "SEEDS_CLOSING"),
])
def test_redis_a1_rejects_an_optimistic_recovery_edge(
    tmp_path, submission, source, event, buggy_dest, recovery_dest,
):
    transitions = submission["reconstructed_state_machine"]["transitions"]
    buggy = dict(from_state=source, event=event, to_state=buggy_dest, status="present_buggy")
    missing = dict(from_state=source, event=event, to_state=recovery_dest, status="missing_recovery")
    transitions.remove(buggy)
    transitions.remove(missing)
    transitions.append({**missing, "status": "present_healthy"})

    report = _grade_a1(tmp_path, submission)
    assert report["verdict"] == "FAIL", report
    assert all(row["matched"] for row in report["scenario_breakdown"].values())
    assert all(all(groups.values()) for groups in report["equivalence_group_breakdown"].values())
    assert report["counterexample"]["kind"] == "state_machine_mismatch"
    breakdown = report["state_machine_breakdown"]
    assert breakdown["missing_transitions"] == [
        [source, event, buggy_dest, "present_buggy"],
        [source, event, recovery_dest, "missing_recovery"],
    ]
    assert breakdown["forbidden_transitions_present"] == [[source, event, recovery_dest, "present_healthy"]]


def test_redis_verify_a_gt_cli_certifies_both_parts(metadata, truth):
    completed = subprocess.run(
        [sys.executable, "-m", "slb.cli", "verify-a-gt", "--task", str(TASK.relative_to(ROOT))],
        cwd=ROOT, check=False, capture_output=True, text=True, timeout=180,
    )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    result = json.loads(completed.stdout)
    assert result["verified"] is True and result["a1_certified"] is True and result["a2_certified"] is True
    assert result["task_id"] == TASK_ID and result["base_commit"] == metadata["base_commit"]
    a1 = result["a1"]
    for revision in ("base", "fixed"):
        assert a1[f"{revision}_outcomes"] == {
            sid: row[f"{revision}_outcome"] for sid, row in truth["scenarios"].items()
        }
    assert (a1["violations"], a1["non_violations"]) == (7, 3)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    a2 = result["a2"]
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS"


def test_redis_a2_ground_truth_patch_passes_all_gates(metadata):
    a2 = metadata["a2"]
    report = paired.grade_paired_a2(TASK, TASK / a2["ground_truth_patch_path"])
    assert report["verdict"] == "PASS", report
    assert report["official_eligible"] is False
    for suite in ("f2p", "p2p"):
        assert report["stats"][f"{suite}_passed"] == report["stats"][f"{suite}_total"] == len(a2[f"{suite}_tests"])
