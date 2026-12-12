"""Certification and release checks for the paired APScheduler wakeup task."""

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

from slb.scoring import _validate_report
from slb.v2.track_a_paired import (
    export_paired_a_task,
    grade_paired_a1,
    grade_paired_a2,
)

TASK_ID = "a21_oss_apscheduler_wakeup_timer_rearm"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
BASE = "4308ec95b94069f5dbdddb6c60fb792dfc8c40a4"
MERGE = "a4cd4d7808d6c3c85bcbd3e3939b60c01098ff25"
PRODUCTION = "src/apscheduler/schedulers/asyncio.py"
HIDDEN_TEST = "tests/test_slb_wakeup_timer_rearm.py"
GROUPS = ("state_carriers", "affected_entrypoints")
# Exercise dotted names, file-qualified names, and identifier normalization.
ALIASES = {
    "state_carriers": {
        "lifecycle": "./src/apscheduler/schedulers/base.py:BaseScheduler.state",
        "delayed_callback": "apscheduler.schedulers.asyncio.AsyncIOScheduler._timeout",
    },
    "affected_entrypoints": {
        "wakeup": "`src/apscheduler/schedulers/asyncio.py::AsyncIOScheduler.wakeup()`",
        "job_processing": "AsyncIOScheduler._process_jobs",
        "install_timer": "asyncio.py:AsyncIOScheduler._start_timer",
        "cancel_timer": "apscheduler.schedulers.asyncio.AsyncIOScheduler._stop_timer",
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
    assert PRODUCTION in entries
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
        MERGE, provenance["upstream_url"], provenance["upstream_pr_title"], provenance["upstream_repo_url"],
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
            "asyncio.py", "base.py", "apscheduler.schedulers", "apscheduler.jobstores",
            "src/apscheduler", "BaseScheduler", "MemoryJobStore", "SQLAlchemyJobStore",
            "_process_jobs", "_wakeup_timer", "_start_timer", "_stop_timer", "_timeout",
            "_eventloop", "jobstore_retry_interval", "get_due_jobs", "get_next_run_time",
            "update_job", "call_later", "call_soon_threadsafe", "a1_prompt.md",
            "a1_scenarios.json", "a1_schema.json", "a1_submission.json",
        ):
            assert spoiler.casefold() not in prompt.casefold(), spoiler
        assert not re.search(r"\b(?:timer|wakeups?|try/except|backoff|rearm\w*)\b", prompt, re.I)
        assert not re.search(r"\bline\s+\d+\b", prompt, re.I)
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


def test_apscheduler_wakeup_bundle_has_offline_base_and_provenance(metadata, pinned_tree):
    assert metadata["private_anchor"] is False
    assert metadata["base_commit"] == BASE
    assert metadata["origin_date"] == "2026-08-31"
    assert metadata["quadrant"] == "business_collab_server"
    assert metadata["family"] == "oss_apscheduler_wakeup_timer_rearm"
    assert metadata["tier"] == 3
    provenance = metadata["provenance"]
    assert provenance["kind"] == "real_oss_pr"
    assert provenance["upstream_repo"] == "agronholm/apscheduler"
    assert provenance["upstream_pr"] == 1132
    assert provenance["upstream_url"] == "https://github.com/agronholm/apscheduler/pull/1132"
    assert provenance["base_commit"] == BASE and provenance["merge_commit"] == MERGE
    assert provenance["merged_at"].startswith(metadata["origin_date"] + "T")
    assert provenance["production_paths"] == [PRODUCTION]
    repo = TASK / metadata["repo_bare_path"]
    assert _git(repo, "rev-parse", "HEAD").decode().strip() == BASE
    assert _git(repo, "rev-parse", "--is-bare-repository").strip() == b"true"
    assert _git(repo, "rev-parse", "--is-shallow-repository").strip() == b"true"
    assert _git(repo, "rev-list", "--all").decode().splitlines() == [BASE]
    assert not _git(repo, "remote").strip()
    assert not (repo / "objects" / "info" / "alternates").exists()
    _git(repo, "fsck", "--full")
    assert sum(path.stat().st_size for path in repo.rglob("*") if path.is_file()) < 512 * 1024
    assert provenance["license"] == "MIT"
    license_path = provenance["license_path"]
    assert license_path in pinned_tree
    assert b"This is the MIT license" in _git(repo, "show", f"HEAD:{license_path}")


def test_apscheduler_wakeup_patch_scope(metadata, pinned_tree):
    a2 = metadata["a2"]
    assert HIDDEN_TEST not in pinned_tree
    for asset, expected in (("ground_truth_patch_path", PRODUCTION), ("test_patch_path", HIDDEN_TEST)):
        patch = (TASK / a2[asset]).read_text(encoding="utf-8")
        assert re.findall(r"^diff --git (.*)$", patch, re.MULTILINE) == [
            f"a/{expected} b/{expected}",
        ]
    for selector in a2["f2p_tests"] + a2["p2p_tests"]:
        assert selector.split("::", 1)[0] == HIDDEN_TEST


def test_apscheduler_wakeup_cli_certifies_both_parts(metadata, truth):
    result = subprocess.run(
        [sys.executable, "-m", "slb.cli", "verify-a-gt", "--task", str(TASK)],
        capture_output=True, text=True, timeout=130,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    cert = json.loads(result.stdout)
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
    assert a1["violations"] == positives == 4
    assert a1["non_violations"] == len(cases) - positives == 6
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL"), a1
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS", a2
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    for result in a2["base_f2p_results"].values():
        assert (result["status"], result["returncode"]) == ("FAIL", 1), result
        assert "1 failed test(s) out of 1" in result["detail"], result


@pytest.fixture
def submission(truth):
    machine = truth["state_machine"]
    assert all(edge["from_state"] != edge["to_state"] for edge in machine["required_transitions"])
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


def test_apscheduler_a1_rejects_wrong_invariant(tmp_path, submission):
    submission["reconstructed_state_machine"]["broken_invariant"] = (
        "EVERY_RUNNING_SCHEDULER_ALWAYS_HAS_TIMER"
    )
    report = _grade_a1(tmp_path, submission, "FAIL")
    assert report["counterexample"] == {
        "kind": "state_machine_mismatch", "missing_states": [], "missing_transitions": [],
        "forbidden_transitions_present": [], "invariant_matched": False, "matched": False,
    }


def test_apscheduler_a1_rejects_autonomous_wakeup_from_stranded_state(tmp_path, submission, truth):
    edge = next(row for row in truth["state_machine"]["forbidden_transitions"]
                if row["from_state"] == "RUNNING_STRANDED")
    submission["reconstructed_state_machine"]["transitions"].append(edge)
    example = _grade_a1(tmp_path, submission, "FAIL")["counterexample"]
    assert example["kind"] == "state_machine_mismatch"
    assert not example["missing_transitions"]
    assert example["forbidden_transitions_present"] == [[
        "RUNNING_STRANDED", "ARMED_WAKEUP", "PROCESSING", "present_healthy",
    ]]


def test_apscheduler_a2_rejects_logging_without_recovery(tmp_path, repair):
    candidate = tmp_path / "log_only.patch"
    reference = repair.read_text(encoding="utf-8")
    assert reference.count("+            wait_seconds = self.jobstore_retry_interval") == 1
    candidate.write_text(reference.replace(
        "+            wait_seconds = self.jobstore_retry_interval", "+            wait_seconds = None",
    ), encoding="utf-8")

    report = _grade_a2(candidate, "FAIL")
    assert report["stats"]["candidate_files_touched"] == [PRODUCTION]
    assert report["error_kind"] == "A2_F2P_FAIL", report
    example = report["counterexample"]
    assert (example["failed_suite"], example["returncode"]) == ("f2p", 1), example
    assert "did not execute without intervention" in example["stdout_tail"], example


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
