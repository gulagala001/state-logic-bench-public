"""Certification and release checks for the paired APScheduler recovery task."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from slb.scoring import _validate_report
from slb.v2.track_a_paired import (
    export_paired_a_task,
    grade_paired_a1,
    grade_paired_a2,
    verify_paired_a_ground_truth,
)

TASK_ID = "a21_oss_apscheduler_schedule_lease_recovery"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
BASE = "3ae6ba9e439d093da443b2702bf9edba006c9e05"
MERGE = "b35d7adacbc352b5fc063bf3e9dee526d11f798b"
MEMORY = "src/apscheduler/datastores/memory.py"
GROUPS = ("state_carriers", "affected_entrypoints")
# Real symbols in file-qualified and dotted references, not just the
# reference grader's first alias in each equivalence group.
ALIASES = {
    "state_carriers": {
        "schedule_owner": "`src/apscheduler/_structures.py::Schedule.acquired_by`",
        "schedule_lease_deadline": "_t_schedules.c.acquired_until",
    },
    "affected_entrypoints": {
        "memory_housekeeping": "`memory.py::MemoryDataStore.cleanup()`",
        "sql_housekeeping": "./src/apscheduler/datastores/sqlalchemy.py:SQLAlchemyDataStore.cleanup",
        "datastore_housekeeping": "MongoDBDataStore.cleanup",
        "schedule_wakeup": "apscheduler._schedulers.async_.AsyncScheduler._process_schedules",
    },
}


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def metadata():
    return _read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth(metadata):
    return _read_json(TASK / metadata["a1"]["ground_truth_path"])


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", f"--git-dir={repo}", *args], check=True, capture_output=True, timeout=20,
    ).stdout


@pytest.fixture(scope="module")
def pinned_tree(metadata):
    repo = TASK / metadata["repo_bare_path"]
    entries = {}
    for record in _git(repo, "ls-tree", "-rtz", "--full-tree", BASE).split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, kind, oid = meta.decode("ascii").split()
        assert kind in {"blob", "tree"}, (kind, path)
        entries[path.decode("utf-8")] = (mode, oid if kind == "blob" else "")
    assert MEMORY in entries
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
def test_apscheduler_export_is_exact_pinned_tree_and_public_assets_only(
    tmp_path, metadata, truth, pinned_tree, part,
):
    out = tmp_path / part.lower()
    export_paired_a_task(TASK, out, part=part)
    prompt_name = f"{part.lower()}_prompt.md"
    public_files = {"task_public.json", prompt_name}
    if part == "A1":
        public_files |= {"a1_scenarios.json", "a1_schema.json"}
    assert {path.name for path in out.iterdir()} == {"workspace", *public_files}
    assert not any(path.is_symlink() for path in out.iterdir())
    assert (out / "workspace").is_dir()
    assert _workspace_tree(out / "workspace") == pinned_tree
    assert _read_json(out / "task_public.json") == {
        "task_format": "v2_paired_a", "task_id": TASK_ID, "base_commit": BASE,
        "track": part, "part": part,
        **{key: metadata[key] for key in ("origin_date", "family", "tier", "quadrant")},
    }

    a1, a2 = metadata["a1"], metadata["a2"]
    private_paths = {
        "task.json", metadata["repo_bare_path"], a1["ground_truth_path"], a1["runner_path"],
        a2["ground_truth_patch_path"], a2["test_patch_path"],
    }
    selectors = a2["f2p_tests"] + a2["p2p_tests"]
    provenance = metadata["provenance"]
    private_markers = {
        MERGE, provenance["upstream_url"], provenance["upstream_issue_url"],
        *private_paths, *(Path(p).name for p in private_paths), *selectors,
    }
    private_markers |= {s.split("::", 1)[0] for s in selectors} - pinned_tree.keys()
    for name in public_files:
        content = (out / name).read_text(encoding="utf-8").casefold()
        for marker in private_markers:
            assert marker.casefold() not in content, (part, name, marker)

    prompt = (out / prompt_name).read_text(encoding="utf-8")
    assert prompt.strip() and prompt == (TASK / metadata[part.lower()]["prompt_path"]).read_text(
        encoding="utf-8",
    )
    if part == "A2":
        for spoiler in (
            "abc.py", "memory.py", "sqlalchemy.py", "mongodb.py", "_structures.py", "_events.py",
            "async_.py", "sync.py", "apscheduler.datastores", "apscheduler.abc", "src/apscheduler",
            "MemoryDataStore", "SQLAlchemyDataStore", "MongoDBDataStore", "acquired_by",
            "acquired_until", "ScheduleUpdated", "_cleanup_loop", "acquire_schedules",
            "release_schedules", "_process_schedules", "extend_acquired_schedule_leases",
            "reap_abandoned_jobs", "get_next_schedule_run_time", "next_fire_time", "_t_schedules",
            "a1_prompt.md", "a1_scenarios.json", "a1_schema.json", "a1_submission.json",
        ):
            assert spoiler.casefold() not in prompt.casefold(), spoiler
        # A natural-language description of routine maintenance is fine, but
        # not naming the method that should implement the repair.
        assert not re.search(r"\bcleanup\b", prompt, re.IGNORECASE)
        return

    scenarios = _read_json(out / "a1_scenarios.json")
    assert set(scenarios) == {"outcome_tokens", "scenarios", "state_machine_spec"}
    assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
    ids = [row["id"] for row in scenarios["scenarios"]]
    assert len(ids) == len(truth["scenarios"]) and set(ids) == truth["scenarios"].keys()
    spec = scenarios["state_machine_spec"]
    assert set(spec) == {"entity", "state_vocabulary", "event_vocabulary", "invariant_vocabulary"}

    # Export itself checks the declared schema against the engine-generated
    # schema; confirm that exact schema is published with the v2.1 vocabulary.
    schema = _read_json(out / "a1_schema.json")
    assert (out / "a1_schema.json").read_bytes() == (TASK / a1["schema_path"]).read_bytes()
    assert set(schema["required"]) == {"scenario_predictions", *GROUPS, "reconstructed_state_machine"}
    assert schema["properties"]["scenario_predictions"]["required"] == ids
    prediction = schema["$defs"]["prediction"]["properties"]
    assert prediction["observed_outcome"]["enum"] == scenarios["outcome_tokens"]
    machine = schema["properties"]["reconstructed_state_machine"]
    assert set(machine["required"]) == {"entity", "states", "transitions", "broken_invariant"}
    assert machine["properties"] == {
        "entity": {"const": spec["entity"]},
        "states": {
            "type": "array", "minItems": 2, "uniqueItems": True,
            "items": {"enum": spec["state_vocabulary"]},
        },
        "transitions": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/transition"}},
        "broken_invariant": {"enum": spec["invariant_vocabulary"]},
    }
    transition = schema["$defs"]["transition"]
    assert set(transition["required"]) == {"from_state", "event", "to_state", "status"}
    assert transition["properties"] == {
        "from_state": {"enum": spec["state_vocabulary"]},
        "event": {"enum": spec["event_vocabulary"]},
        "to_state": {"enum": spec["state_vocabulary"]},
        "status": {"enum": ["present_healthy", "present_buggy", "missing_recovery"]},
    }


def test_apscheduler_verifier_certifies_both_parts(metadata, truth):
    assert metadata["base_commit"] == BASE
    assert metadata["provenance"]["merge_commit"] == MERGE
    cert = verify_paired_a_ground_truth(TASK)
    for flag in ("verified", "a1_certified", "a2_certified"):
        assert cert[flag] is True, cert
    assert cert["task_id"] == TASK_ID and cert["base_commit"] == BASE

    a1, a2 = cert["a1"], cert["a2"]
    for phase in ("base", "fixed"):
        assert a1[f"{phase}_outcomes"] == {
            sid: row[f"{phase}_outcome"] for sid, row in truth["scenarios"].items()
        }
    cases = truth["scenarios"]
    assert len(cases) == 10
    positives = sum(row["violates_contract"] for row in cases.values())
    assert a1["violations"] == positives >= 4
    assert a1["non_violations"] == len(cases) - positives >= 4
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL"), a1
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS", a2
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    for result in a2["base_f2p_results"].values():
        assert (result["status"], result["returncode"]) == ("FAIL", 1), result


@pytest.fixture
def submission(truth):
    machine = truth["state_machine"]
    for section in GROUPS:
        assert ALIASES[section].keys() == truth[section].keys()
    return {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        **{section: list(ALIASES[section].values()) for section in GROUPS},
        "reconstructed_state_machine": {
            "entity": machine["entity"],
            "states": list(machine["required_states"]),
            "transitions": [row.copy() for row in machine["required_transitions"]],
            "broken_invariant": machine["broken_invariant"],
        },
    }


def _assert_verdict(report: dict, part: str, verdict: str) -> dict:
    assert (report["task_id"], report["track"], report["verdict"]) == (TASK_ID, part, verdict), report
    return report


def _grade_a2(patch: Path, verdict: str) -> dict:
    report = _assert_verdict(grade_paired_a2(TASK, patch), "A2", verdict)
    validated, _ = _validate_report(json.loads(json.dumps(report, allow_nan=False)), 0)
    assert validated == report
    return report


def _grade_a1(tmp_path: Path, submission: dict, verdict: str) -> dict:
    path = tmp_path / "a1_submission.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    return _assert_verdict(grade_paired_a1(TASK, path), "A1", verdict)


def test_apscheduler_a1_accepts_explicit_as_is_reconstruction(tmp_path, submission, truth):
    report = _grade_a1(tmp_path, submission, "PASS")
    assert report["counterexample"] is None
    assert report["state_machine_breakdown"]["matched"] is True
    pos = sum(row["violates_contract"] for row in truth["scenarios"].values())
    neg = len(truth["scenarios"]) - pos
    assert len(report["coverage"]) == 1
    assert report["coverage"][0].startswith(f"A1_CERTIFIED(pos={pos},neg={neg},unknown_excluded=0")


@pytest.mark.parametrize("mutation", ["omit_edge", "mark_healthy"])
def test_apscheduler_a1_rejects_wrong_recovery_edge(tmp_path, submission, mutation):
    transitions = submission["reconstructed_state_machine"]["transitions"]
    edge = next(row for row in transitions if row["status"] == "missing_recovery")
    expected = [edge[key] for key in ("from_state", "event", "to_state", "status")]
    if mutation == "omit_edge":
        transitions.remove(edge)
    else:
        edge["status"] = "present_healthy"
    report = _grade_a1(tmp_path, submission, "FAIL")
    example = report["counterexample"]
    assert example["kind"] == "state_machine_mismatch"
    assert example["missing_transitions"] == [expected]
    assert example["forbidden_transitions_present"] == (
        [[*expected[:-1], "present_healthy"]] if mutation == "mark_healthy" else []
    )
    assert example["missing_states"] == [] and example["invariant_matched"] is True


def test_apscheduler_a1_rejects_optimistic_predictions(tmp_path, submission, truth):
    submission["scenario_predictions"] = {
        sid: {"observed_outcome": row["fixed_outcome"], "violates_contract": False}
        for sid, row in truth["scenarios"].items()
    }
    report = _grade_a1(tmp_path, submission, "FAIL")
    example = report["counterexample"]
    assert example["kind"] == "scenario_mismatch"
    assert truth["scenarios"][example["scenario_id"]]["violates_contract"] is True
    assert example["matches"] == {"observed_outcome": False, "violates_contract": False}
    assert report["state_machine_breakdown"]["matched"] is True


@pytest.mark.parametrize("section", GROUPS)
def test_apscheduler_a1_rejects_missing_equivalence_group(tmp_path, submission, section):
    group = next(iter(ALIASES[section]))
    submission[section].remove(ALIASES[section][group])
    report = _grade_a1(tmp_path, submission, "FAIL")
    assert report["counterexample"] == {
        "kind": "missing_equivalence_group", "section": section, "group_id": group,
    }


@pytest.fixture(scope="module")
def repair(metadata):
    return TASK / metadata["a2"]["ground_truth_patch_path"]


def test_apscheduler_a2_accepts_exact_reference_patch(metadata, repair):
    report = _grade_a2(repair, "PASS")
    assert report["stats"]["base_commit"] == BASE
    assert report["official_eligible"] is False  # Trusted host-local regression test.
    for kind in ("f2p", "p2p"):
        count = len(metadata["a2"][f"{kind}_tests"])
        assert report["stats"][f"{kind}_total"] == report["stats"][f"{kind}_passed"] == count > 0
        assert f"A2_{kind.upper()}({count}/{count})" in report["coverage"]


def test_apscheduler_a2_rejects_memory_only_repair(tmp_path, metadata, repair):
    changes = re.split(r"(?=^diff --git )", repair.read_text(encoding="utf-8"), flags=re.MULTILINE)
    header = f"diff --git a/{MEMORY} b/{MEMORY}\n"
    memory_changes = [change for change in changes if change.startswith(header)]
    assert len(memory_changes) == 1
    candidate = tmp_path / "memory_only.patch"
    candidate.write_text(memory_changes[0], encoding="utf-8")

    report = _grade_a2(candidate, "FAIL")
    assert report["stats"]["candidate_files_touched"] == [MEMORY]
    assert report["error_kind"] == "A2_F2P_FAIL", report
    example = report["counterexample"]
    assert (example["failed_suite"], example["returncode"]) == ("f2p", 1), example
    failures = re.findall(r"^FAILED (\S+)", example["stdout_tail"], re.MULTILINE)
    sqlite_selectors = [
        selector for selector in metadata["a2"]["f2p_tests"]
        if re.search(r"sqlite|sqlalchemy", selector, re.IGNORECASE)
    ]
    assert sqlite_selectors, metadata["a2"]["f2p_tests"]
    assert set(failures) & set(sqlite_selectors), example


def test_apscheduler_a2_rejects_empty_patch(tmp_path):
    candidate = tmp_path / "empty.patch"
    candidate.write_bytes(b"")
    report = _grade_a2(candidate, "FAIL")
    assert report["error_kind"] == "EMPTY_CANDIDATE_PATCH"


@pytest.mark.parametrize("target", ["hidden_f2p", "tracked_tests"])
def test_apscheduler_a2_rejects_test_editing_patch(tmp_path, metadata, pinned_tree, repair, target):
    rel = (
        metadata["a2"]["f2p_tests"][0].split("::", 1)[0]
        if target == "hidden_f2p" else "tests/test_schedulers.py"
    )
    header = f"diff --git a/{rel} b/{rel}\n"
    if rel in pinned_tree:
        repo = TASK / metadata["repo_bare_path"]
        before = _git(repo, "show", f"{BASE}:{rel}").decode("utf-8").splitlines(keepends=True)
        old_name = f"a/{rel}"
    else:
        assert target == "hidden_f2p"
        before, old_name = [], "/dev/null"
        header += "new file mode 100644\n"
    edit = header + "".join(difflib.unified_diff(
        before, ["# Candidate test edit\n", *before], old_name, f"b/{rel}",
    ))
    candidate = tmp_path / "edits_tests.patch"
    candidate.write_text(repair.read_text(encoding="utf-8").rstrip("\n") + "\n" + edit, encoding="utf-8")
    report = _grade_a2(candidate, "INVALID")
    assert report["error_kind"] == "INVALID_CANDIDATE_PATCH"
    assert rel in report["error_message"], report
