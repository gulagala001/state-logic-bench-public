"""Offline release checks for the paired Undici Cache rollback task (Node 24)."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import stat
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest

from slb.v2 import track_a_paired as paired

ROOT = Path(__file__).resolve().parents[1]
TASK_ID = "a22_oss_undici_cache_batch_rollback"
TASK = ROOT / "examples" / "tasks_v2_2" / TASK_ID
BASE = "789001cdb570ae6fef93bcd18e3d65d13fc5ace6"
MERGE = "161e78eb364b80d0db5235ec9eff1ba862de6a93"
SOURCE = "lib/web/cache/cache.js"
MERGED_BLOB = "7e030a17291ae0b151c17e15642046ae9b8a2a69"
HIDDEN_TEST = "test/slb_cache_batch_rollback.test.js"
GITLINKS = {"test/fixtures/cache-tests", "test/web-platform-tests/wpt"}


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def blob_id(content: bytes) -> str:
    return hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()


def bare_git(*args: str) -> bytes:
    return subprocess.check_output(["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=20)


@pytest.fixture(scope="module")
def metadata():
    return read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth():
    return read_json(TASK / "a1_ground_truth.json")


@pytest.fixture(scope="module")
def pinned_tree():
    entries = {}
    for record in bare_git("ls-tree", "-rz", BASE).split(b"\0"):
        if record:
            info, path = record.split(b"\t", 1)
            mode, kind, oid = info.decode("ascii").split()
            assert (mode, kind) in {("100644", "blob"), ("100755", "blob"), ("160000", "commit")}
            entries[path.decode("utf-8")] = (mode, oid)
    return entries


def test_bundle_pins_only_the_real_base(metadata, pinned_tree):
    assert {key: metadata[key] for key in (
        "task_id", "base_commit", "task_format", "track", "supported_parts", "language",
        "origin_date", "family", "tier", "quadrant",
    )} == {
        "task_id": TASK_ID, "base_commit": BASE, "task_format": "v2_paired_a", "track": "A",
        "supported_parts": ["A1", "A2"], "language": "javascript", "origin_date": "2026-11-23",
        "family": "oss_undici_cache_batch_rollback", "tier": 3, "quadrant": "business_collab_server",
    }
    provenance = metadata["provenance"]
    assert provenance["upstream_repo"] == "nodejs/undici" and provenance["upstream_pr"] == 6245
    assert (provenance["base_commit"], provenance["merge_commit"], provenance["license"]) == (BASE, MERGE, "MIT")
    assert provenance["merged_at"] == "2026-11-23T07:03:28Z"
    assert provenance["production_files"] == [SOURCE]
    assert bare_git("show", f"{BASE}:LICENSE").startswith(b"MIT License\n")
    assert not (TASK / "repo_bare" / "refs" / ".gitkeep").exists()
    assert bare_git("rev-parse", "--is-shallow-repository").strip() == b"true"
    assert bare_git("show-ref").splitlines() == [f"{BASE} refs/heads/base".encode("ascii")]
    assert bare_git("symbolic-ref", "HEAD").strip() == b"refs/heads/base"
    objects = bare_git("cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)")
    assert [line for line in objects.splitlines() if line.endswith(b" commit")] == [f"{BASE} commit".encode()]
    bare_git("fsck", "--full")
    assert {path for path, (mode, _) in pinned_tree.items() if mode == "160000"} == GITLINKS

    a2 = metadata["a2"]
    assert a2["test_command"] == ["node", "--test"]
    assert len(a2["f2p_tests"]) >= 3 and len(a2["p2p_tests"]) >= 5
    selectors = a2["f2p_tests"] + a2["p2p_tests"]
    assert len(selectors) == len(set(selectors))
    assert all(re.fullmatch(rf"{re.escape(HIDDEN_TEST)}::[a-z][a-z0-9_]*", sel) for sel in selectors)


def test_verify_a_gt_cli_certifies_both_parts(metadata, truth):
    run = subprocess.run(
        [sys.executable, "-m", "slb.cli", "verify-a-gt", "--task", str(TASK)], cwd=ROOT,
        capture_output=True, text=True, timeout=150,
    )
    assert run.returncode == 0, (run.stdout, run.stderr)
    cert = json.loads(run.stdout)
    assert cert["verified"] is True, cert
    assert cert["a1_certified"] is True and cert["a2_certified"] is True, cert
    assert (cert["task_id"], cert["base_commit"]) == (TASK_ID, BASE)
    a1 = cert["a1"]
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {
            sid: row[f"{version}_outcome"] for sid, row in truth["scenarios"].items()
        }
    assert (a1["violations"], a1["non_violations"]) == (3, 5)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    a2 = cert["a2"]
    assert all(a2[gate] is True for gate in (
        "base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed",
    )), a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    assert all((case["status"], case["returncode"]) == ("FAIL", 1) for case in a2["base_f2p_results"].values())


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_is_exact_base_and_does_not_leak_private_assets(tmp_path, part, metadata, pinned_tree):
    out = tmp_path / "export"
    paired.export_paired_a_task(TASK, out, part=part)
    prompt = f"{part.lower()}_prompt.md"
    public = {"task_public.json", prompt}
    if part == "A1":
        public |= {"a1_scenarios.json", "a1_schema.json"}
    assert {path.name for path in out.iterdir()} == public | {"workspace"}
    assert not any(path.is_symlink() for path in out.rglob("*"))
    assert (out / prompt).read_bytes() == (TASK / prompt).read_bytes()
    assert read_json(out / "task_public.json") == {
        "part": part, "track": part,
        **{key: metadata[key] for key in (
            "task_format", "task_id", "base_commit", "origin_date", "family", "tier", "quadrant", "language",
        )},
    }
    private = (
        "provenance", "repo_bare", "a1_ground_truth.json", "a1_runner.py", "ground_truth.patch", "test.patch",
        "base_outcome", "fixed_outcome", "required_transitions", "forbidden_transitions", "6245",
        MERGE, MERGED_BLOB, metadata["provenance"]["upstream_url"], HIDDEN_TEST,
    )
    for name in public:
        text = (out / name).read_text(encoding="utf-8").casefold()
        assert not any(item.casefold() in text for item in private), name
    if part == "A1":
        for name in ("a1_scenarios.json", "a1_schema.json"):
            assert (out / name).read_bytes() == (TASK / name).read_bytes()
        scenarios = read_json(out / "a1_scenarios.json")
        assert set(scenarios) == {"scenarios", "outcome_tokens", "state_machine_spec"}
        assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
        assert "reconstructed_state_machine" in read_json(out / "a1_schema.json")["required"]

    workspace = out / "workspace"
    exported = {}
    for path in workspace.rglob("*"):
        if not path.is_dir():
            mode = path.stat().st_mode
            assert stat.S_ISREG(mode), path
            exported[path.relative_to(workspace).as_posix()] = (
                "100755" if mode & stat.S_IXUSR else "100644", blob_id(path.read_bytes()),
            )
    assert exported == {path: record for path, record in pinned_tree.items() if record[0] != "160000"}
    for gitlink in GITLINKS:
        target = workspace / gitlink
        assert target.is_dir() and not any(target.iterdir())


def test_a2_prompt_only_describes_public_symptoms():
    text = (TASK / "a2_prompt.md").read_text(encoding="utf-8")
    assert all(term in text for term in ("caches.open(", ".addAll(", ".match(", "InvalidStateError"))
    assert not re.search(r"\b(?:lib|src|test|tests)/|\.js\b|#[A-Za-z_]\w*", text)
    for spoiler in (
        "relevantRequestResponseList", "batchCacheOperations", "backupCache", "addedItems", "queryCache",
        "backing", "array", "reference", "snapshot", "in place", "in-place", "rebind", "splice",
        "root cause", "ground_truth", "reconstructed_state_machine", "test.patch", "github.com", "6245", BASE, MERGE,
    ):
        assert spoiler.casefold() not in text.casefold(), spoiler


@pytest.mark.parametrize("case", ["as_is", "optimistic_predictions", "optimistic_transitions", "missing_carrier"])
def test_grade_a1_checks_predictions_identifiers_and_transitions(tmp_path, truth, case):
    machine = truth["state_machine"]
    submission = {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        "state_carriers": [aliases[0] for aliases in truth["state_carriers"].values()],
        "affected_entrypoints": [aliases[0] for aliases in truth["affected_entrypoints"].values()],
        "reconstructed_state_machine": {
            "entity": machine["entity"], "states": machine["required_states"],
            "transitions": [row.copy() for row in machine["required_transitions"]],
            "broken_invariant": machine["broken_invariant"],
        },
    }
    if case == "optimistic_predictions":
        sid = "write_after_empty_failure"
        submission["scenario_predictions"][sid] = {
            "observed_outcome": truth["scenarios"][sid]["fixed_outcome"], "violates_contract": False,
        }
    elif case == "optimistic_transitions":
        for row in submission["reconstructed_state_machine"]["transitions"]:
            row["status"] = "present_healthy"
    elif case == "missing_carrier":
        submission["state_carriers"].remove("backupCache")
    path = tmp_path / "submission.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    report = paired.grade_paired_a1(TASK, path)
    if case == "as_is":
        assert report["verdict"] == "PASS", report
        assert report["state_machine_breakdown"]["matched"] is True
    else:
        assert report["verdict"] == "FAIL", report
        assert report["counterexample"]["kind"] == {
            "optimistic_predictions": "scenario_mismatch", "optimistic_transitions": "state_machine_mismatch",
            "missing_carrier": "missing_equivalence_group",
        }[case]


@pytest.fixture
def workspace(tmp_path):
    out = tmp_path / "export"
    paired.export_paired_a_task(TASK, out, part="A2")
    return out / "workspace"


def apply_patch(workspace: Path, path: Path) -> None:
    subprocess.run(["git", "apply", str(path)], cwd=workspace, check=True, timeout=10)


def test_named_base_cases_execute_and_fail_by_assertion_in_native_junit(tmp_path, metadata, workspace):
    apply_patch(workspace, TASK / "test.patch")
    expected = {
        selector.split("::", 1)[1]: gate
        for gate in ("f2p", "p2p") for selector in metadata["a2"][f"{gate}_tests"]
    }
    junit = tmp_path / "base.xml"
    run = subprocess.run(
        ["node", "--test", "--test-reporter=junit", f"--test-reporter-destination={junit}",
         f"--test-name-pattern=^(?:{'|'.join(map(re.escape, expected))})$", HIDDEN_TEST],
        cwd=workspace, capture_output=True, text=True, timeout=15,
    )
    assert run.returncode == 1, (run.stdout, run.stderr)
    rows = ElementTree.parse(junit).findall(".//testcase")
    assert sorted(row.attrib["name"] for row in rows) == sorted(expected)
    for row in rows:
        assert row.find("skipped") is None and row.find("error") is None
        failure = row.find("failure")
        assert (failure is not None) == (expected[row.attrib["name"]] == "f2p"), ElementTree.tostring(row)
        if failure is not None:
            assert "AssertionError" in ElementTree.tostring(row, encoding="unicode")


def make_patch(path: Path, original: str, edited: str) -> Path:
    path.write_text(
        f"diff --git a/{SOURCE} b/{SOURCE}\n" + "".join(difflib.unified_diff(
            original.splitlines(keepends=True), edited.splitlines(keepends=True),
            fromfile=f"a/{SOURCE}", tofile=f"b/{SOURCE}",
        )), encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("repair", ["upstream", "staged_batch"])
def test_grade_a2_accepts_two_repairs(tmp_path, workspace, metadata, repair):
    source = workspace / SOURCE
    if repair == "upstream":
        patch = TASK / "ground_truth.patch"
        apply_patch(workspace, patch)
        assert blob_id(source.read_bytes()) == MERGED_BLOB
    else:
        # Independent repair: operate on a detached working copy, query it
        # throughout the batch, and publish only once the batch is valid.
        original = source.read_text(encoding="utf-8")
        start = original.index("  #batchCacheOperations (operations) {")
        end = original.index("\n  /**", start)
        batch = original[start:end].replace(
            "    const cache = this.#relevantRequestResponseList\n\n    // 2.\n    const backupCache = [...cache]",
            "    const shared = this.#relevantRequestResponseList\n    const cache = shared.slice()",
        ).replace(
            "requestResponses = this.#queryCache(operation.request, operation.options)",
            "requestResponses = this.#queryCache(operation.request, operation.options, cache)",
        ).replace(
            "requestResponses = this.#queryCache(operation.request)",
            "requestResponses = this.#queryCache(operation.request, undefined, cache)",
        )
        batch = batch[:batch.index("    } catch (e)")].replace("    try {", "    const apply = () => {")
        batch += """    }
    const results = apply()
    shared.length = 0
    for (const entry of cache) shared.push(entry)
    return results
  }
"""
        assert "const cache = shared.slice()" in batch and "backupCache" not in batch
        patch = make_patch(tmp_path / "staged_batch.patch", original, original[:start] + batch + original[end:])
    report = paired.grade_paired_a2(TASK, patch)
    assert report["verdict"] == "PASS", report
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    assert report["stats"]["candidate_files_touched"] == [SOURCE]
    for gate in ("f2p", "p2p"):
        assert report["stats"][f"{gate}_passed"] == len(metadata["a2"][f"{gate}_tests"])


@pytest.mark.parametrize("fault", ["empty", "clears_on_rejection", "wrong_delete_result"])
def test_grade_a2_rejects_incomplete_and_regressing_patches(tmp_path, workspace, metadata, fault):
    patch = tmp_path / "candidate.patch"
    if fault == "empty":
        patch.write_text("", encoding="utf-8")
        report = paired.grade_paired_a2(TASK, patch)
        assert (report["verdict"], report["error_kind"]) == ("FAIL", "EMPTY_CANDIDATE_PATCH"), report
        return

    source = workspace / SOURCE
    original = source.read_text(encoding="utf-8")
    apply_patch(workspace, TASK / "ground_truth.patch")
    fixed = source.read_text(encoding="utf-8")
    if fault == "clears_on_rejection":
        old = "        cache.push(backupCache[i])"
        new = "        // Incorrectly discard the saved entry."
        gate = "f2p"
    else:
        old = "cacheJobPromise.resolve(!!requestResponses?.length)"
        new = "cacheJobPromise.resolve(true)"
        gate = "p2p"
    assert fixed.count(old) == 1
    make_patch(patch, original, fixed.replace(old, new))
    report = paired.grade_paired_a2(TASK, patch)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", f"A2_{gate.upper()}_FAIL"), report
    assert report["counterexample"]["failed_suite"] == gate
    assert report["counterexample"]["returncode"] == 1
    if gate == "p2p":
        assert report["stats"]["f2p_passed"] == len(metadata["a2"]["f2p_tests"])
