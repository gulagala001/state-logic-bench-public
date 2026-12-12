"""Offline release checks for the paired ws redirect task (Node 24)."""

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
TASK_ID = "a22_oss_ws_redirect_error_close"
TASK = ROOT / "examples" / "tasks_v2_2" / TASK_ID
BASE = "d3872194f8f82e30732e6fbd89ea8cd4014b3474"
MERGE = "fc667e495bd63052ac78fc2a149dbf948d1d3d02"
SOURCE = "lib/websocket.js"
# PR #2359's production hunk applied to the pinned PR base, not the squash
# merge's parent, which already includes unrelated changes to this source.
FIXED_BLOB = "34ee98da74ed5bd06f1176ff5284c614d6d563ad"
HIDDEN_TEST = "test/slb_ws_redirect_error_close.test.js"


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def blob_id(content: bytes) -> str:
    return hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()


def bare_git(*args: str) -> bytes:
    return subprocess.check_output(["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=15)


@pytest.fixture(scope="module")
def metadata():
    return read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth():
    return read_json(TASK / "a1_ground_truth.json")


def test_bundle_pins_only_the_real_base(metadata):
    assert {key: metadata[key] for key in (
        "task_id", "base_commit", "task_format", "track", "supported_parts", "language",
        "origin_date", "family", "tier", "quadrant",
    )} == {
        "task_id": TASK_ID, "base_commit": BASE, "task_format": "v2_paired_a", "track": "A",
        "supported_parts": ["A1", "A2"], "language": "javascript", "origin_date": "2026-11-13",
        "family": "oss_ws_redirect_error_close", "tier": 3, "quadrant": "client_interaction",
    }
    provenance = metadata["provenance"]
    assert (provenance["upstream_repo"], provenance["upstream_pr"]) == ("websockets/ws", 2359)
    assert (provenance["base_commit"], provenance["merge_commit"], provenance["license"]) == (BASE, MERGE, "MIT")
    assert provenance["merged_at"] == "2026-11-13T14:35:27Z"
    assert provenance["production_files"] == [SOURCE]
    assert b"Permission is hereby granted, free of charge" in bare_git("show", f"{BASE}:LICENSE")
    assert not json.loads(bare_git("show", f"{BASE}:package.json")).get("dependencies")

    assert not (TASK / "repo_bare" / "refs" / ".gitkeep").exists()
    assert bare_git("rev-parse", "--is-shallow-repository").strip() == b"true"
    assert bare_git("show-ref").splitlines() == [f"{BASE} refs/heads/base".encode("ascii")]
    assert bare_git("symbolic-ref", "HEAD").strip() == b"refs/heads/base"
    objects = bare_git("cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)")
    assert [line for line in objects.splitlines() if line.endswith(b" commit")] == [f"{BASE} commit".encode()]
    bare_git("fsck", "--full")

    a2 = metadata["a2"]
    assert a2["test_command"] == ["node", "--test"]
    assert len(a2["f2p_tests"]) == 4 and len(a2["p2p_tests"]) == 5
    selectors = a2["f2p_tests"] + a2["p2p_tests"]
    assert len(selectors) == len(set(selectors))
    assert all(re.fullmatch(rf"{re.escape(HIDDEN_TEST)}::[a-z][a-z0-9_]*", sel) for sel in selectors)


def test_verify_a_gt_cli_certifies_both_parts(metadata, truth):
    run = subprocess.run(
        [sys.executable, "-m", "slb.cli", "verify-a-gt", "--task", str(TASK)], cwd=ROOT,
        capture_output=True, text=True, timeout=150,
    )
    assert run.returncode == 0, (run.stdout, run.stderr)
    report = json.loads(run.stdout)
    assert report["verified"] is True, report
    assert report["a1_certified"] is True and report["a2_certified"] is True, report
    assert (report["task_id"], report["base_commit"]) == (TASK_ID, BASE)
    a1 = report["a1"]
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {
            sid: row[f"{version}_outcome"] for sid, row in truth["scenarios"].items()
        }
    assert (a1["violations"], a1["non_violations"]) == (3, 5)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    a2 = report["a2"]
    assert all(a2[gate] is True for gate in (
        "base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed",
    )), a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    assert all((row["status"], row["returncode"]) == ("FAIL", 1) for row in a2["base_f2p_results"].values())


@pytest.fixture(scope="module")
def pinned_tree():
    records = {}
    for record in bare_git("ls-tree", "-rz", BASE).split(b"\0"):
        if record:
            info, path = record.split(b"\t", 1)
            mode, kind, oid = info.decode("ascii").split()
            assert kind == "blob" and mode in {"100644", "100755"}
            records[path.decode("utf-8")] = (mode, oid)
    return records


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
        "base_outcome", "fixed_outcome", "required_transitions", "forbidden_transitions", "2359",
        MERGE, FIXED_BLOB, metadata["provenance"]["upstream_url"], HIDDEN_TEST,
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
    assert exported == pinned_tree


def test_a2_prompt_only_describes_public_symptoms():
    text = (TASK / "a2_prompt.md").read_text(encoding="utf-8")
    assert all(term in text for term in (
        "new WebSocket(url, { agent, followRedirects: true })", "http.Agent", "HTTP 302", "ws://", "wss://",
        "ERR_INVALID_PROTOCOL", "`error`", "`close`", "`CLOSED`", "uncaught exception", "throw synchronously",
    ))
    assert not re.search(r"\b(?:lib|src|test|tests)/|\.js\b|\b_[A-Za-z_]\w*", text)
    for spoiler in (
        "initAsClient", "_redirects", "emitErrorAndClose", "emitClose", "abortHandshake", "request(opts)",
        "response callback", "response handler", "wrap", "try/catch", "root cause", "ground_truth",
        "reconstructed_state_machine", "github.com", "2359", BASE, MERGE,
    ):
        assert spoiler.casefold() not in text.casefold(), spoiler


@pytest.mark.parametrize(("case", "mismatch"), [
    ("as_is", None),
    ("optimistic_outcome", "scenario_mismatch"),
    ("optimistic_machine", "state_machine_mismatch"),
    ("missing_carrier", "missing_equivalence_group"),
])
def test_grade_a1_checks_predictions_identifiers_and_transitions(tmp_path, truth, case, mismatch):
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
    if case == "optimistic_outcome":
        sid = "later_incompatible_hop"
        submission["scenario_predictions"][sid] = {
            "observed_outcome": truth["scenarios"][sid]["fixed_outcome"], "violates_contract": False,
        }
    elif case == "optimistic_machine":
        for row in submission["reconstructed_state_machine"]["transitions"]:
            row["status"] = "present_healthy"
    elif case == "missing_carrier":
        submission["state_carriers"].remove("WebSocket._req")
    path = tmp_path / "submission.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    report = paired.grade_paired_a1(TASK, path)
    if mismatch is None:
        assert report["verdict"] == "PASS", report
        assert report["state_machine_breakdown"]["matched"] is True
    else:
        assert report["verdict"] == "FAIL", report
        assert report["counterexample"]["kind"] == mismatch


@pytest.fixture
def workspace(tmp_path):
    out = tmp_path / "export"
    paired.export_paired_a_task(TASK, out, part="A2")
    return out / "workspace"


def apply_patch(workspace: Path, path: Path) -> None:
    subprocess.run(["git", "apply", str(path)], cwd=workspace, check=True, timeout=10)


def test_named_base_cases_execute_in_native_junit(tmp_path, metadata, workspace):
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
        name = row.attrib["name"]
        assert row.find("skipped") is None and row.find("error") is None
        failure = row.find("failure")
        assert (failure is not None) == (expected[name] == "f2p"), ElementTree.tostring(row)
        if failure is not None:
            assert failure.attrib["type"] == "uncaughtException"
            message = "Agent refused to make the next connection" if name.startswith("redirect_agent_") else "ERR_INVALID_PROTOCOL"
            assert message in (failure.text or "")


def make_patch(path: Path, original: str, edited: str) -> Path:
    assert original != edited
    path.write_text(
        f"diff --git a/{SOURCE} b/{SOURCE}\n" + "".join(difflib.unified_diff(
            original.splitlines(keepends=True), edited.splitlines(keepends=True),
            fromfile=f"a/{SOURCE}", tofile=f"b/{SOURCE}",
        )), encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("repair", ["upstream", "handle_at_redirect_boundary"])
def test_grade_a2_accepts_two_repairs(tmp_path, workspace, metadata, repair):
    source = workspace / SOURCE
    if repair == "upstream":
        patch = TASK / "ground_truth.patch"
        apply_patch(workspace, patch)
        assert blob_id(source.read_bytes()) == FIXED_BLOB
    else:
        # Handle failed redirected setup at its call site instead. Keep the
        # initial constructor unchanged; do not reclassify a listener's throw
        # after the new request has successfully been created.
        original = source.read_text(encoding="utf-8")
        old = "      initAsClient(websocket, addr, protocols, options);"
        new = """      try {
        initAsClient(websocket, addr, protocols, options);
      } catch (err) {
        if (websocket._req !== req || websocket.readyState !== WebSocket.CONNECTING) throw err;
        websocket._req = null;
        emitErrorAndClose(websocket, err);
      }"""
        assert original.count(old) == 1
        patch = make_patch(tmp_path / "redirect_boundary.patch", original, original.replace(old, new))
    report = paired.grade_paired_a2(TASK, patch)
    assert report["verdict"] == "PASS", report
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    assert report["stats"]["candidate_files_touched"] == [SOURCE]
    for gate in ("f2p", "p2p"):
        assert report["stats"][f"{gate}_passed"] == len(metadata["a2"][f"{gate}_tests"])


@pytest.mark.parametrize(("fault", "gate"), [
    ("empty", None), ("protocol_only", "f2p"), ("close_only", "f2p"), ("swallows_first_throw", "p2p"),
])
def test_grade_a2_rejects_incomplete_and_regressing_patches(tmp_path, workspace, metadata, fault, gate):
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
    if fault == "close_only":
        old = "      emitErrorAndClose(websocket, err);\n      return;\n    }\n\n    if (websocket._redirects)"
        new = old.replace("emitErrorAndClose(websocket, err)", "websocket.emitClose()")
    else:
        old = "      if (websocket._redirects === 0) throw err;"
        new = {
            "protocol_only": "      if (websocket._redirects === 0 || err.code !== 'ERR_INVALID_PROTOCOL') throw err;",
            "swallows_first_throw": "      if (websocket._redirects === 0) return;",
        }[fault]
    assert fixed.count(old) == 1
    make_patch(patch, original, fixed.replace(old, new))
    report = paired.grade_paired_a2(TASK, patch)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", f"A2_{gate.upper()}_FAIL"), report
    assert report["counterexample"]["failed_suite"] == gate
    assert report["counterexample"]["returncode"] == 1
    if gate == "p2p":
        assert report["stats"]["f2p_passed"] == len(metadata["a2"]["f2p_tests"])
