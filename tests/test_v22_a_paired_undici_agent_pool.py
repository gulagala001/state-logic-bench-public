"""Offline certification and grading checks for the paired Undici task (Node 24)."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import stat
import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest

from slb.v2 import track_a_paired as paired

TASK_ID = "a22_oss_undici_agent_aborted_pool_close"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_2" / TASK_ID
BASE = "02c4f8c6e39787fba79cdc7d1912be63ddace0ed"
MERGE = "700fa4ff44c2b64bf634cf624eaa1347c32762d3"
SOURCE = "lib/dispatcher/agent.js"
HIDDEN_TEST = "test/slb_agent_aborted_pool.test.js"
GITLINKS = {
    "test/fixtures/cache-tests": "1000acb7071ed401a654160f13d27c2a8a0139cc",
    "test/web-platform-tests/wpt": "250a471e25c3d6f977f6117d65f1852216118e63",
}


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def bare_git(*args: str) -> bytes:
    return subprocess.check_output(
        ["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=20,
    )


@pytest.fixture(scope="module")
def metadata() -> dict:
    return read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth() -> dict:
    return read_json(TASK / "a1_ground_truth.json")


def test_bundle_pins_only_the_real_base(metadata, pinned_tree):
    assert metadata["base_commit"] == BASE
    assert metadata["language"] == "javascript"
    assert metadata["a2"]["test_command"] == ["node", "--test"]
    provenance = metadata["provenance"]
    assert (provenance["upstream_repo"], provenance["upstream_pr"], provenance["upstream_issue"]) == (
        "nodejs/undici", 6211, 6204,
    )
    assert (provenance["base_commit"], provenance["merge_commit"], provenance["license"]) == (
        BASE, MERGE, "MIT",
    )
    assert not (TASK / "repo_bare" / "refs" / ".gitkeep").exists()
    assert sum(p.stat().st_size for p in (TASK / "repo_bare").rglob("*") if p.is_file()) <= 3_000_000
    assert bare_git("rev-parse", "--is-shallow-repository").splitlines() == [b"true"]
    assert bare_git("show-ref").splitlines() == [f"{BASE} refs/heads/base".encode("ascii")]
    commits = [
        row for row in bare_git("cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)").splitlines()
        if row.endswith(b" commit")
    ]
    assert commits == [f"{BASE} commit".encode("ascii")]
    bare_git("fsck", "--full")
    assert {path: oid for path, (mode, oid) in pinned_tree.items() if mode == "160000"} == GITLINKS

    selectors = metadata["a2"]["f2p_tests"] + metadata["a2"]["p2p_tests"]
    assert len(metadata["a2"]["f2p_tests"]) >= 3
    assert len(metadata["a2"]["p2p_tests"]) >= 5
    assert len(set(selectors)) == len(selectors)
    assert all(re.fullmatch(rf"{re.escape(HIDDEN_TEST)}::[a-zA-Z][a-zA-Z0-9_]*", sel) for sel in selectors)


def test_verify_ground_truth_certifies_both_parts(metadata, truth):
    cert = paired.verify_paired_a_ground_truth(TASK)
    assert cert["verified"] is True, cert
    assert cert["a1_certified"] is True and cert["a2_certified"] is True, cert
    assert (cert["task_id"], cert["base_commit"]) == (TASK_ID, BASE)
    a1 = cert["a1"]
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {
            sid: row[f"{version}_outcome"] for sid, row in truth["scenarios"].items()
        }
    flips = {
        sid for sid, outcome in a1["base_outcomes"].items() if outcome != a1["fixed_outcomes"][sid]
    }
    assert flips == {sid for sid, row in truth["scenarios"].items() if row["violates_contract"]}
    assert a1["violations"] >= 3 and a1["non_violations"] >= 3
    assert 6 <= a1["violations"] + a1["non_violations"] <= 8
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")

    a2 = cert["a2"]
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    for test in a2["base_f2p_results"].values():
        assert (test["status"], test["returncode"]) == ("FAIL", 1), test


def test_named_base_cases_run_in_native_junit(tmp_path, metadata):
    out = tmp_path / "export"
    paired.export_paired_a_task(TASK, out, part="A2")
    workspace = out / "workspace"
    subprocess.run(["git", "apply", str(TASK / "test.patch")], cwd=workspace, check=True, timeout=10)
    junit = tmp_path / "base.xml"
    expected = {
        sel.split("::", 1)[1]: suite
        for suite in ("f2p", "p2p") for sel in metadata["a2"][f"{suite}_tests"]
    }
    result = subprocess.run(
        ["node", "--test", "--test-reporter=junit", f"--test-reporter-destination={junit}",
         f"--test-name-pattern=^(?:{'|'.join(map(re.escape, expected))})$", HIDDEN_TEST],
        cwd=workspace, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    # Supplement certification: a runner/file-level error must not stand in
    # for a named F2P assertion, even if both produce exit code 1.
    rows = ElementTree.parse(junit).findall(".//testcase")
    assert sorted(row.attrib["name"] for row in rows) == sorted(expected)
    for row in rows:
        assert row.find("skipped") is None and row.find("error") is None
        failed = row.find("failure") is not None
        assert failed == (expected[row.attrib["name"]] == "f2p"), ElementTree.tostring(row)


@pytest.fixture(scope="module")
def pinned_tree() -> dict[str, tuple[str, str]]:
    entries = {}
    for record in bare_git("ls-tree", "-rz", BASE).split(b"\0"):
        if record:
            info, path = record.split(b"\t", 1)
            mode, kind, oid = info.decode("ascii").split()
            assert (mode, kind) in {("100644", "blob"), ("100755", "blob"), ("160000", "commit")}, record
            entries[path.decode("utf-8")] = (mode, oid)
    return entries


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_contains_exact_base_and_no_private_assets(tmp_path, metadata, pinned_tree, part):
    out = tmp_path / part.lower()
    paired.export_paired_a_task(TASK, out, part=part)
    name = f"{part.lower()}_prompt.md"
    public = {"task_public.json", name}
    if part == "A1":
        public |= {"a1_scenarios.json", "a1_schema.json"}
    assert {path.name for path in out.iterdir()} == public | {"workspace"}
    assert not any(path.is_symlink() for path in out.rglob("*"))
    assert (out / name).read_bytes() == (TASK / name).read_bytes()
    assert read_json(out / "task_public.json") == {
        "part": part, "track": part,
        **{key: metadata[key] for key in (
            "task_format", "task_id", "base_commit", "origin_date", "family", "tier", "quadrant", "language",
        )},
    }
    secrets = {
        "provenance", "ground_truth.patch", "test.patch", "a1_ground_truth.json", "a1_runner.py",
        "repo_bare", MERGE, metadata["provenance"]["upstream_url"], HIDDEN_TEST,
        "base_outcome", "fixed_outcome", "required_transitions", "forbidden_transitions",
    }
    for filename in public:
        text = (out / filename).read_text(encoding="utf-8").casefold()
        assert not any(secret.casefold() in text for secret in secrets), filename

    if part == "A1":
        scenarios = read_json(out / "a1_scenarios.json")
        assert scenarios == read_json(TASK / "a1_scenarios.json")
        assert set(scenarios) == {"outcome_tokens", "scenarios", "state_machine_spec"}
        assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
        assert read_json(out / "a1_schema.json") == read_json(TASK / "a1_schema.json")
        assert "reconstructed_state_machine" in read_json(out / "a1_schema.json")["required"]

    workspace = out / "workspace"
    materialized = {}
    for path in workspace.rglob("*"):
        if not path.is_dir():
            mode = path.stat().st_mode
            assert stat.S_ISREG(mode), path
            content = path.read_bytes()
            blob = f"blob {len(content)}\0".encode("ascii") + content
            materialized[path.relative_to(workspace).as_posix()] = (
                "100755" if mode & stat.S_IXUSR else "100644", hashlib.sha1(blob).hexdigest(),
            )
    assert materialized == {path: entry for path, entry in pinned_tree.items() if entry[0] != "160000"}
    # As with an upstream checkout that does not initialize submodules, the
    # pinned gitlinks have no fetched contents and must not add any files.
    for path in GITLINKS:
        gitlink = workspace / path
        assert not gitlink.exists() or (gitlink.is_dir() and not any(gitlink.iterdir()))


def test_a2_prompt_is_public_symptoms_only():
    text = (TASK / "a2_prompt.md").read_text(encoding="utf-8")
    assert all(term in text for term in ("Agent", "fetch", "agent.stats", "cancel()"))
    assert not re.search(r"\b(?:lib|src|test|tests)/|\.js\b|\bk[A-Z]\w*\b", text)
    for spoiler in (
        "closeClientIfUnused", "queueMicrotask", "setImmediate", "_resume", "GOAWAY",
        "microtask", "event loop", "client map", "requeue", "prunes", "recheck", "root cause", "defer",
        "6211", "6204", "github.com", BASE, MERGE, "state_machine", "ground_truth", "test.patch",
    ):
        assert spoiler.casefold() not in text.casefold(), spoiler


@pytest.fixture
def a1_submission(truth):
    machine = truth["state_machine"]
    return {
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


@pytest.mark.parametrize("case", ["as_is", "optimistic_prediction", "optimistic_state_machine"])
def test_grade_a1_checks_predictions_and_state_machine(tmp_path, a1_submission, truth, case):
    if case == "optimistic_prediction":
        sid = next(sid for sid, row in truth["scenarios"].items() if row["violates_contract"])
        a1_submission["scenario_predictions"][sid] = {
            "observed_outcome": truth["scenarios"][sid]["fixed_outcome"], "violates_contract": False,
        }
    elif case == "optimistic_state_machine":
        for row in a1_submission["reconstructed_state_machine"]["transitions"]:
            row["status"] = "present_healthy"
    path = tmp_path / "a1_submission.json"
    path.write_text(json.dumps(a1_submission), encoding="utf-8")
    report = paired.grade_paired_a1(TASK, path)
    if case == "as_is":
        assert report["verdict"] == "PASS", report
        assert report["state_machine_breakdown"]["matched"] is True
    else:
        assert report["verdict"] == "FAIL", report
        assert report["counterexample"]["kind"] == {
            "optimistic_prediction": "scenario_mismatch",
            "optimistic_state_machine": "state_machine_mismatch",
        }[case]


def test_grade_a2_accepts_upstream_fix(metadata):
    report = paired.grade_paired_a2(TASK, TASK / "ground_truth.patch")
    assert report["verdict"] == "PASS", report
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    assert report["stats"]["candidate_files_touched"] == [SOURCE]
    for suite in ("f2p", "p2p"):
        assert report["stats"][f"{suite}_passed"] == len(metadata["a2"][f"{suite}_tests"])


def test_grade_a2_rejects_empty_patch(tmp_path):
    patch = tmp_path / "empty.patch"
    patch.write_bytes(b"")
    report = paired.grade_paired_a2(TASK, patch)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", "EMPTY_CANDIDATE_PATCH"), report


def test_grade_a2_rejects_fix_that_breaks_agent_close(tmp_path, metadata):
    out = tmp_path / "export"
    paired.export_paired_a_task(TASK, out, part="A2")
    workspace = out / "workspace"
    source = workspace / SOURCE
    original = source.read_text(encoding="utf-8")
    subprocess.run(["git", "apply", str(TASK / "ground_truth.patch")], cwd=workspace, check=True, timeout=10)
    fixed = source.read_bytes()
    assert hashlib.sha1(f"blob {len(fixed)}\0".encode("ascii") + fixed).hexdigest() == (
        "a73ba2e054130ce7270bb1b52dde0730cbf76f6a"  # exact upstream merged blob
    )
    fixed_text = fixed.decode("utf-8")
    assert fixed_text.count("closePromises.push(dispatcher.close())") == 1
    broken = fixed_text.replace("closePromises.push(dispatcher.close())", "closePromises.push(Promise.resolve())")
    patch = tmp_path / "breaks_explicit_close.patch"
    patch.write_text(
        f"diff --git a/{SOURCE} b/{SOURCE}\n" + "".join(difflib.unified_diff(
            original.splitlines(keepends=True), broken.splitlines(keepends=True),
            fromfile=f"a/{SOURCE}", tofile=f"b/{SOURCE}",
        )),
        encoding="utf-8",
    )
    report = paired.grade_paired_a2(TASK, patch)
    assert report["verdict"] == "FAIL", report
    assert report["error_kind"] == "A2_P2P_FAIL", report
    assert report["stats"]["f2p_passed"] == len(metadata["a2"]["f2p_tests"])
    assert report["counterexample"]["failed_suite"] == "p2p"
    assert report["counterexample"]["returncode"] == 1
