"""Offline acceptance checks for the paired Zod task, using native Node 24."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest

from slb.v2 import track_a_paired as paired

TASK_ID = "a23_oss_zod_cyclic_memo_reparse"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_3" / TASK_ID
BARE = TASK / "repo_bare"
BASE = "2a343ed2a4ffbea73fb83862ee1e317662292481"
BASE_TREE = "35e2469901e37d3fd4e0ea8d2afea19d24b47fd4"
MERGE = "5c2b41f2d6f0f5b1fed1bfd66165b74580d60b82"
MERGED_BLOB = "07145693277712d8b04c8e4667310388e442e81c"
SOURCE = "packages/zod/src/v4/core/memoizer.ts"
HIDDEN_TEST = "slb-tests/zod-cyclic-parse.test.ts"
LOADER = "slb-tests/resolve-zod-source.mjs"


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def bare_git(*args: str) -> bytes:
    return subprocess.check_output(["git", f"--git-dir={BARE}", *args], timeout=20)


def cli(*args: str) -> dict:
    result = subprocess.run(
        [sys.executable, "-m", "slb.cli", *args],
        text=True, capture_output=True, timeout=90,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def blob_sha(content: bytes) -> str:
    return hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()


@pytest.fixture(scope="module")
def metadata() -> dict:
    return read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth() -> dict:
    return read_json(TASK / "a1_ground_truth.json")


@pytest.fixture(scope="module")
def pinned_tree() -> dict[str, tuple[str, str]]:
    entries = {}
    for record in bare_git("ls-tree", "-rz", BASE).split(b"\0"):
        if record:
            info, path = record.split(b"\t", 1)
            mode, kind, oid = info.decode("ascii").split()
            assert kind == "blob" and mode in {"100644", "100755", "120000"}, record
            entries[path.decode("utf-8")] = (mode, oid)
    return entries


def test_frozen_repository_pins_exact_upstream_base(metadata, pinned_tree):
    assert (metadata["task_format"], metadata["language"], metadata["quadrant"]) == (
        "v2_paired_a", "typescript", "system_tools_lang",
    )
    assert (metadata["base_commit"], metadata["origin_date"]) == (BASE, "2026-11-22")
    upstream = metadata["provenance"]
    assert (upstream["upstream_repo"], upstream["upstream_pr"], upstream["license"]) == (
        "colinhacks/zod", 6768, "MIT",
    )
    assert (upstream["base_commit"], upstream["merge_commit"]) == (BASE, MERGE)
    assert bare_git("rev-parse", f"{BASE}^{{tree}}").decode().strip() == BASE_TREE
    assert (BARE / "refs/heads/base").read_text().strip() == BASE
    assert (BARE / "HEAD").read_text().strip() == "ref: refs/heads/base"
    assert (BARE / "shallow").read_text().strip() == BASE
    assert not (BARE / "refs/.gitkeep").exists()
    assert bare_git("show-ref").decode().splitlines() == [f"{BASE} refs/heads/base"]
    objects = bare_git("cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)")
    assert [row.decode() for row in objects.splitlines() if row.endswith(b" commit")] == [f"{BASE} commit"]
    bare_git("fsck", "--full", "--strict")
    assert {"LICENSE", "packages/zod/LICENSE", "packages/zod/src/v4/index.ts", SOURCE} <= pinned_tree.keys()
    assert {HIDDEN_TEST, LOADER}.isdisjoint(pinned_tree)
    assert metadata["a2"]["test_command"] == ["node", "--experimental-transform-types", f"--import=./{LOADER}", "--test"]


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_slb_export_hides_author_assets_and_keeps_upstream_blobs(tmp_path, metadata, pinned_tree, part):
    destination = tmp_path / part.lower()
    cli("export", "--task", str(TASK), "--track", part, "--out", str(destination))
    assert {path.name for path in destination.iterdir()} == {TASK_ID}
    out = destination / TASK_ID
    prompt = f"{part.lower()}_prompt.md"
    public = {"task_public.json", prompt}
    if part == "A1":
        public |= {"a1_schema.json", "a1_scenarios.json"}
    assert {path.name for path in out.iterdir()} == public | {"workspace"}
    assert (out / prompt).read_bytes() == (TASK / prompt).read_bytes()
    assert read_json(out / "task_public.json") == {
        "track": part, "part": part,
        **{key: metadata[key] for key in (
            "task_format", "task_id", "family", "origin_date", "base_commit", "tier", "quadrant", "language",
        )},
    }
    private_markers = {
        "ground_truth", "test.patch", "a1_runner.py", "provenance", "repo_bare", MERGE,
        HIDDEN_TEST, LOADER, metadata["provenance"]["upstream_url"],
        "base_outcome", "fixed_outcome", "required_transitions", "forbidden_transitions",
    }
    for filename in public:
        text = (out / filename).read_text(encoding="utf-8").casefold()
        assert not any(marker.casefold() in text for marker in private_markers), filename
    if part == "A1":
        assert "reconstructed_state_machine" in read_json(out / "a1_schema.json")["required"]
        public_scenarios = read_json(out / "a1_scenarios.json")
        assert set(public_scenarios) == {"scenarios", "outcome_tokens", "state_machine_spec"}
        assert all(set(row) == {"id", "description"} for row in public_scenarios["scenarios"])

    # Compare the frozen Git tree byte for byte (including upstream symlinks),
    # so no private asset can be accidentally included inside workspace/.
    workspace = out / "workspace"
    materialized = {}
    for path in workspace.rglob("*"):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if stat.S_ISLNK(mode):
            assert path.resolve(strict=True).is_relative_to(workspace.resolve())
            gitmode, content = "120000", os.fsencode(os.readlink(path))
        else:
            assert stat.S_ISREG(mode)
            gitmode, content = ("100755" if mode & stat.S_IXUSR else "100644"), path.read_bytes()
        materialized[path.relative_to(workspace).as_posix()] = (gitmode, blob_sha(content))
    assert materialized == pinned_tree


def test_a2_prompt_mentions_only_public_behavior():
    text = (TASK / "a2_prompt.md").read_text(encoding="utf-8")
    assert all(term in text for term in ("Zod v4", ".catch()", "z.union()", "sync", "async"))
    assert not re.search(r"\b(?:packages|src|core|tests?)/|\.(?:[cm]?[jt]s|patch)\b|_zod|~link", text)
    for spoiler in (
        "memoizer", "cache", "invalidate", "reparse", "recompute", "rollback", "dependency", "placeholder",
        "waitFor", "blockedOn", "backEdges", "runChecks", "handleCatchResult", "handleUnionResults",
        "Entry.issues", "payload.memo", "6768", "github.com", BASE, MERGE, "state_machine",
    ):
        assert spoiler.casefold() not in text.casefold(), spoiler


def test_slb_verify_a_gt_certifies_both_parts(metadata, truth):
    cert = cli("verify-a-gt", "--task", str(TASK))
    assert cert["verified"] is True, cert
    assert (cert["a1_certified"], cert["a2_certified"]) == (True, True), cert
    a1 = cert["a1"]
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {
            sid: row[f"{version}_outcome"] for sid, row in truth["scenarios"].items()
        }
    assert (a1["violations"], a1["non_violations"]) == (4, 4)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")

    a2 = cert["a2"]
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    for test in a2["base_f2p_results"].values():
        assert (test["status"], test["returncode"]) == ("FAIL", 1), test


def test_native_node_junit_records_every_named_test_on_base_and_fixed(tmp_path, metadata):
    out = tmp_path / "export"
    paired.export_paired_a_task(TASK, out, part="A2")
    workspace = out / "workspace"
    subprocess.run(["git", "apply", str(TASK / "test.patch")], cwd=workspace, check=True, timeout=10)
    groups = {
        suite: {selector.split("::", 1)[1] for selector in metadata["a2"][f"{suite}_tests"]}
        for suite in ("f2p", "p2p")
    }
    names = groups["f2p"] | groups["p2p"]
    assert len(groups["f2p"]) == len(groups["p2p"]) == 6 and len(names) == 12
    for fixed in (False, True):
        if fixed:
            subprocess.run(["git", "apply", str(TASK / "ground_truth.patch")], cwd=workspace, check=True, timeout=10)
            assert blob_sha((workspace / SOURCE).read_bytes()) == MERGED_BLOB
        junit = tmp_path / f"{fixed}.xml"
        result = subprocess.run(
            [*metadata["a2"]["test_command"], "--test-reporter=junit", f"--test-reporter-destination={junit}",
             f"--test-name-pattern=^(?:{'|'.join(map(re.escape, sorted(names)))})$", HIDDEN_TEST],
            cwd=workspace, capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == (0 if fixed else 1), (result.stdout, result.stderr)
        rows = ElementTree.parse(junit).findall(".//testcase")
        assert sorted(row.attrib["name"] for row in rows) == sorted(names)
        for row in rows:
            assert row.find("skipped") is None and row.find("error") is None
            failure = row.find("failure")
            assert (failure is not None) == (not fixed and row.attrib["name"] in groups["f2p"])
            if failure is not None:
                assert "AssertionError" in ElementTree.tostring(failure, encoding="unicode")


@pytest.mark.parametrize("wrong", [None, "healthy_shortcut", "wrong_invariant"])
def test_a1_requires_state_machine_not_just_correct_predictions(tmp_path, truth, wrong):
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
    if wrong == "healthy_shortcut":
        buggy = next(row for row in submission["reconstructed_state_machine"]["transitions"]
                     if row["status"] == "present_buggy")
        buggy["status"] = "present_healthy"
    elif wrong == "wrong_invariant":
        submission["reconstructed_state_machine"]["broken_invariant"] = "EVERY_ERROR_MUST_ESCAPE_CATCH"
    path = tmp_path / "submission.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    report = paired.grade_paired_a1(TASK, path)
    if wrong is None:
        assert report["verdict"] == "PASS", report
        assert report["state_machine_breakdown"]["matched"] is True
    else:
        assert report["verdict"] == "FAIL", report
        assert report["counterexample"]["kind"] == "state_machine_mismatch"
        if wrong == "healthy_shortcut":
            assert report["counterexample"]["forbidden_transitions_present"]
        else:
            assert report["counterexample"]["invariant_matched"] is False
