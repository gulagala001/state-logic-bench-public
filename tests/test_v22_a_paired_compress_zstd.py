"""Offline certification, export isolation and repair grading for zstd close/flush."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import stat
import subprocess
from pathlib import Path

import pytest

from slb.track_a.a2_grader import extract_patch_touched_paths
from slb.v2 import track_a_paired as paired

TASK_ID = "a22_oss_compress_zstd_close_pending"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_2" / TASK_ID
BASE = "f5e3ebe4c238a2337c4c64a5f03649740d47b07f"
MERGE = "8559c0d77224a6f659770d7978a1cf9fb6509b56"
FIXED_BLOB = "4a5ecd2f294f67d23bd7533d119a6b319ed4cb5e"
SOURCE = "zstd/encoder.go"
HIDDEN = "zstd/slb_close_pending_test.go"


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def bare_git(*args: str) -> bytes:
    return subprocess.check_output(["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=25)


def blob_sha(content: bytes) -> str:
    return hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()


@pytest.fixture(scope="module")
def metadata():
    return read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth():
    return read_json(TASK / "a1_ground_truth.json")


def test_bundle_pins_only_the_real_base(metadata):
    assert (metadata["base_commit"], metadata["language"], metadata["origin_date"]) == (
        BASE, "go", "2026-11-26",
    )
    provenance = metadata["provenance"]
    assert (provenance["upstream_repo"], provenance["upstream_pr"], provenance["license"]) == (
        "klauspost/compress", 1351, "BSD-3-Clause",
    )
    assert (provenance["base_commit"], provenance["merge_commit"], provenance["production_files"]) == (
        BASE, MERGE, [SOURCE],
    )
    assert bare_git("rev-parse", "--is-shallow-repository").strip() == b"true"
    assert bare_git("symbolic-ref", "HEAD").strip() == b"refs/heads/base"
    assert bare_git("show-ref").splitlines() == [f"{BASE} refs/heads/base".encode()]
    assert not list((TASK / "repo_bare" / "refs").rglob(".gitkeep"))
    objects = bare_git("cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)")
    assert [row for row in objects.splitlines() if row.startswith(b"commit ")] == [f"commit {BASE}".encode()]
    bare_git("fsck", "--full")
    assert not bare_git("ls-tree", BASE, "--", HIDDEN, "zstd/slb_a1_close_pending_test.go")

    a2 = metadata["a2"]
    assert a2["test_command"] == ["go", "test"]
    for key, path in (("ground_truth_patch_path", SOURCE), ("test_patch_path", HIDDEN)):
        assert extract_patch_touched_paths((TASK / a2[key]).read_text(encoding="utf-8")) == (None, (path,))
    for key, minimum in (("f2p_tests", 4), ("p2p_tests", 5)):
        selectors = a2[key]
        assert len(set(selectors)) == len(selectors) >= minimum
        assert all(re.fullmatch(rf"{re.escape(HIDDEN)}::Test[A-Z][A-Za-z0-9]*", sel) for sel in selectors)
    assert not set(a2["f2p_tests"]) & set(a2["p2p_tests"])


def test_verify_ground_truth_certifies_both_parts(metadata, truth):
    cert = paired.verify_paired_a_ground_truth(TASK)
    assert cert["verified"] and cert["a1_certified"] and cert["a2_certified"], cert
    assert (cert["task_id"], cert["base_commit"]) == (TASK_ID, BASE)
    a1 = cert["a1"]
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {
            sid: row[f"{version}_outcome"] for sid, row in truth["scenarios"].items()
        }
    assert a1["violations"] >= 3 and a1["non_violations"] >= 3
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    a2 = cert["a2"]
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    for row in a2["base_f2p_results"].values():
        assert (row["status"], row["returncode"]) == ("FAIL", 1)
        assert row["detail"].startswith("Verified 1 failed go test(s)")


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_is_exact_base_and_excludes_private_bundle(tmp_path, metadata, part):
    out = tmp_path / part
    paired.export_paired_a_task(TASK, out, part=part)
    prompt = f"{part.lower()}_prompt.md"
    public = {prompt, "task_public.json"}
    if part == "A1":
        public |= {"a1_scenarios.json", "a1_schema.json"}
    assert {path.name for path in out.iterdir()} == public | {"workspace"}
    assert not any(path.is_symlink() for path in out.rglob("*"))
    assert read_json(out / "task_public.json") == {
        "part": part, "track": part,
        **{key: metadata[key] for key in (
            "task_format", "task_id", "base_commit", "origin_date", "family", "tier", "quadrant", "language",
        )},
    }
    private_terms = (
        "a1_ground_truth.json", "a1_probe_test.go", "a1_runner.py", "ground_truth.patch",
        "test.patch", "repo_bare", MERGE, FIXED_BLOB, HIDDEN, "#1351",
        metadata["provenance"]["upstream_url"], "base_outcome", "fixed_outcome", "required_transitions",
    )
    for name in public:
        text = (out / name).read_text(encoding="utf-8")
        assert not any(term.casefold() in text.casefold() for term in private_terms), name
    prompt_text = (out / prompt).read_text(encoding="utf-8")
    assert not re.search(r"\b[0-9a-f]{40}\b|\bzstd/|(?:encoder|encoder_test)\.go|\b(?:s\.wg|s\.wWg|nextBlock)\b", prompt_text)

    tree = {}
    for record in bare_git("ls-tree", "-rz", BASE).split(b"\0"):
        if record:
            entry, path = record.split(b"\t", 1)
            mode, kind, oid = entry.decode().split()
            assert kind == "blob" and mode in {"100644", "100755"}, record
            tree[path.decode()] = (mode, oid)
    workspace = out / "workspace"
    entries = {}
    for path in workspace.rglob("*"):
        if not path.is_dir():
            mode = path.stat().st_mode
            assert stat.S_ISREG(mode), path
            entries[path.relative_to(workspace).as_posix()] = (
                "100755" if mode & stat.S_IXUSR else "100644", blob_sha(path.read_bytes()),
            )
    assert entries == tree
    subprocess.run(["git", "apply", str(TASK / "ground_truth.patch")], cwd=workspace, check=True, timeout=10)
    assert blob_sha((workspace / SOURCE).read_bytes()) == FIXED_BLOB


def test_a2_prompt_uses_public_symptoms_only():
    text = (TASK / "a2_prompt.md").read_text(encoding="utf-8")
    assert all(name in text for name in ("Flush", "Close", "ResetContentSize", "destination"))
    assert not re.search(r"\b(?:WaitGroup|writeErr|encoderState|nextBlock)\b|github\.com|#1351", text)


@pytest.mark.parametrize("case", ["as_is", "optimistic_prediction", "optimistic_machine", "contradictory_edge"])
def test_a1_grades_the_actual_error_paths(tmp_path, truth, case):
    machine = truth["state_machine"]
    submission = {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        **{key: [aliases[0] for aliases in truth[key].values()] for key in ("state_carriers", "affected_entrypoints")},
        "reconstructed_state_machine": {
            "entity": machine["entity"], "states": machine["required_states"],
            "transitions": [row.copy() for row in machine["required_transitions"]],
            "broken_invariant": machine["broken_invariant"],
        },
    }
    transitions = submission["reconstructed_state_machine"]["transitions"]
    if case == "optimistic_prediction":
        sid = "flush_after_read_error"
        submission["scenario_predictions"][sid] = {
            "observed_outcome": truth["scenarios"][sid]["fixed_outcome"], "violates_contract": False,
        }
    elif case == "optimistic_machine":
        for transition in transitions:
            transition["status"] = "present_healthy"
    elif case == "contradictory_edge":
        transitions.append(machine["forbidden_transitions"][0])
    path = tmp_path / "solution.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    report = paired.grade_paired_a1(TASK, path)
    if case == "as_is":
        assert report["verdict"] == "PASS", report
        assert report["state_machine_breakdown"]["matched"] is True
    else:
        assert report["verdict"] == "FAIL", report
        expected = "scenario_mismatch" if case == "optimistic_prediction" else "state_machine_mismatch"
        assert report["counterexample"]["kind"] == expected, report


def replace_once(text: str, before: str, after: str) -> str:
    assert text.count(before) == 1
    return text.replace(before, after, 1)


def candidate_patch(tmp_path: Path, repair: str) -> Path:
    original = bare_git("show", f"{BASE}:{SOURCE}").decode("utf-8")
    head, stream = original.split("func (e *Encoder) Flush() error {", 1)
    flush, close = stream.split("func (e *Encoder) Close() error {", 1)
    if repair in {"independent", "encode_only", "discard_write_error"}:
        # Keep success paths as-is; explicitly drain only before early error returns.
        wait = "\t\ts.wg.Wait()\n"
        if repair != "encode_only":
            wait += "\t\ts.wWg.Wait()\n"
        nested_wait = "".join("\t" + line for line in wait.splitlines(keepends=True))
        flush = replace_once(flush, "\t\tif err != nil {\n", "\t\tif err != nil {\n" + nested_wait)
        close = replace_once(close, "\terr := e.nextBlock(true)\n\tif err != nil {\n",
                             "\terr := e.nextBlock(true)\n\tif err != nil {\n" + wait)
        close = replace_once(close, "\t\tif s.nInput != s.frameContentSize {\n",
                             "\t\tif s.nInput != s.frameContentSize {\n" + nested_wait)
        if repair == "discard_write_error":
            flush = replace_once(flush, "\treturn s.writeErr\n", "\treturn nil\n")
    else:
        raise AssertionError(repair)
    changed = head + "func (e *Encoder) Flush() error {" + flush + "func (e *Encoder) Close() error {" + close
    diff = difflib.unified_diff(original.splitlines(keepends=True), changed.splitlines(keepends=True),
                                fromfile=f"a/{SOURCE}", tofile=f"b/{SOURCE}")
    path = tmp_path / "candidate.patch"
    path.write_text(f"diff --git a/{SOURCE} b/{SOURCE}\n" + "".join(diff), encoding="utf-8")
    return path


def test_a2_accepts_an_independent_repair(tmp_path, metadata):
    report = paired.grade_paired_a2(TASK, candidate_patch(tmp_path, "independent"))
    assert report["verdict"] == "PASS", report
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    assert report["stats"]["candidate_files_touched"] == [SOURCE]
    for suite in ("f2p", "p2p"):
        assert report["stats"][f"{suite}_passed"] == len(metadata["a2"][f"{suite}_tests"])


@pytest.mark.parametrize(("repair", "suite", "failed_test"), [
    ("encode_only", "f2p", "TestSLBFlushDrainsAfterReadError"),
    ("discard_write_error", "p2p", "TestSLBAsyncFlushReportsPendingWriteError"),
])
def test_a2_rejects_incomplete_repairs(tmp_path, repair, suite, failed_test):
    report = paired.grade_paired_a2(TASK, candidate_patch(tmp_path, repair))
    assert (report["verdict"], report["error_kind"]) == ("FAIL", f"A2_{suite.upper()}_FAIL"), report
    assert report["counterexample"]["failed_suite"] == suite
    assert f"--- FAIL: {failed_test} " in report["counterexample"]["stdout_tail"]
