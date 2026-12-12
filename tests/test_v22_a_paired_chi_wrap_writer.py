"""Offline provenance, export, and grading checks for the paired chi task."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import stat
import subprocess
from pathlib import Path

import pytest

from slb.v2 import track_a_paired as paired

TASK_ID = "a22_oss_chi_wrap_writer_readfrom_status"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_2" / TASK_ID
BASE = "167e1e3bd039d060696b99c8da4e876ae04f42c1"
MERGE = "9f8adb1aabaa8a91180a821111d3f8e668d1c0bf"
FIXED_BLOB = "8c26c49bf421ff0816363be117c9f6706a409f2a"
SOURCE = "middleware/wrap_writer.go"
HIDDEN_TEST = "middleware/slb_wrap_writer_readfrom_test.go"


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def bare_git(*args: str) -> bytes:
    return subprocess.check_output(["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=20)


def blob_sha(content: bytes) -> str:
    header = f"blob {len(content)}\0".encode("ascii")
    return hashlib.sha1(header + content).hexdigest()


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
            assert kind == "blob" and mode in {"100644", "100755"}, record
            entries[path.decode("utf-8")] = (mode, oid)
    return entries


def test_bundle_pins_one_authentic_shallow_commit(metadata, pinned_tree):
    assert (metadata["base_commit"], metadata["language"], metadata["origin_date"]) == (
        BASE, "go", "2026-10-18",
    )
    provenance = metadata["provenance"]
    assert (provenance["upstream_repo"], provenance["upstream_pr"], provenance["license"]) == (
        "go-chi/chi", 1213, "MIT",
    )
    assert (provenance["base_commit"], provenance["merge_commit"], provenance["production_files"]) == (
        BASE, MERGE, [SOURCE],
    )
    assert provenance["merged_at"] == "2026-10-18T13:50:22Z"
    assert b"MIT License" in bare_git("show", f"{BASE}:{provenance['license_path']}")
    mod = bare_git("show", f"{BASE}:go.mod").decode("utf-8")
    assert [line for line in mod.splitlines() if line and not line.startswith("//")] == [
        "module github.com/go-chi/chi/v5", "go 1.24",
    ]
    repo = TASK / "repo_bare"
    assert bare_git("rev-parse", "--is-shallow-repository").strip() == b"true"
    assert (repo / "shallow").read_text().splitlines() == [BASE]
    assert bare_git("show-ref").splitlines() == [f"{BASE} refs/heads/base".encode("ascii")]
    assert bare_git("symbolic-ref", "HEAD").strip() == b"refs/heads/base"
    assert not list((repo / "refs").rglob(".gitkeep"))
    assert not (repo / "objects" / "info" / "alternates").exists()
    assert len(list((repo / "objects" / "pack").glob("*.pack"))) == 1
    commits = [oid for oid, kind, _ in map(bytes.split, bare_git(
        "cat-file", "--batch-all-objects", "--batch-check",
    ).splitlines()) if kind == b"commit"]
    assert commits == [BASE.encode("ascii")]
    assert not bare_git("fsck", "--full").strip()

    assert HIDDEN_TEST not in pinned_tree
    a2 = metadata["a2"]
    assert a2["test_command"] == ["go", "test"]
    f2p, p2p = a2["f2p_tests"], a2["p2p_tests"]
    assert len(set(f2p + p2p)) == len(f2p) + len(p2p)
    assert len(f2p) >= 3 and len(p2p) >= 5
    patch = (TASK / "test.patch").read_text(encoding="utf-8")
    assert re.findall(r"^diff --git .*$", patch, re.MULTILINE) == [f"diff --git a/{HIDDEN_TEST} b/{HIDDEN_TEST}"]
    names = re.findall(r"^\+func (Test\w+)\(t \*testing\.T\)", patch, re.MULTILINE)
    assert {f"{HIDDEN_TEST}::{name}" for name in names} == set(f2p + p2p)


def test_ground_truth_patch_reproduces_upstream_source_blob(tmp_path):
    patch = TASK / "ground_truth.patch"
    lines = patch.read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if line.startswith("diff --git ")] == [f"diff --git a/{SOURCE} b/{SOURCE}"]
    target = tmp_path / SOURCE
    target.parent.mkdir()
    target.write_bytes(bare_git("show", f"{BASE}:{SOURCE}"))
    subprocess.run(["git", "apply", str(patch)], cwd=tmp_path, check=True, timeout=10)
    assert blob_sha(target.read_bytes()) == FIXED_BLOB


def test_ground_truth_certifies_both_parts(metadata, truth):
    cert = paired.verify_paired_a_ground_truth(TASK)
    assert cert["verified"] and cert["a1_certified"] and cert["a2_certified"], cert
    assert (cert["task_id"], cert["base_commit"]) == (TASK_ID, BASE)
    a1 = cert["a1"]
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {
            sid: row[f"{version}_outcome"] for sid, row in truth["scenarios"].items()
        }
    assert (a1["violations"], a1["non_violations"]) == (3, 5)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    a2 = cert["a2"]
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    for selector, row in a2["base_f2p_results"].items():
        assert (row["status"], row["returncode"]) == ("FAIL", 1), row
        assert selector.split("::")[1] in row["detail"], row


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_contains_only_public_assets_and_exact_base(tmp_path, metadata, pinned_tree, part):
    out = tmp_path / part.lower()
    paired.export_paired_a_task(TASK, out, part=part)
    prompt = f"{part.lower()}_prompt.md"
    public = {prompt, "task_public.json"}
    if part == "A1":
        public |= {"a1_scenarios.json", "a1_schema.json"}
    assert {p.name for p in out.iterdir()} == public | {"workspace"}
    assert not any(path.is_symlink() for path in out.rglob("*"))
    assert read_json(out / "task_public.json") == {
        "part": part, "track": part,
        **{key: metadata[key] for key in (
            "task_format", "task_id", "base_commit", "origin_date", "family", "tier", "quadrant", "language",
        )},
    }
    private = {
        "#1213", MERGE, FIXED_BLOB, metadata["provenance"]["upstream_url"], SOURCE, HIDDEN_TEST,
        "a1_runner.py", "a1_ground_truth.json", "ground_truth.patch", "test.patch", "repo_bare",
        "f2p_tests", "p2p_tests", "base_outcome", "fixed_outcome", "required_transitions", "forbidden_transitions",
    }
    for filename in public - {"task_public.json"}:
        text = (out / filename).read_text(encoding="utf-8")
        assert text == (TASK / filename).read_text(encoding="utf-8")
        assert not any(term.casefold() in text.casefold() for term in private | {BASE}), filename
    if part == "A2":
        text = (out / prompt).read_text(encoding="utf-8")
        assert all(term in text for term in ("io.Copy", "WriteHeader", "202", "502"))
        assert not re.search(r"\.go\b|\bwroteHeader\b|\bbasicWriter\b|\bmaybeWriteHeader\b|\bhttpFancyWriter\b", text)

    workspace = out / "workspace"
    materialized = {}
    for path in workspace.rglob("*"):
        if not path.is_dir():
            mode = path.stat().st_mode
            assert stat.S_ISREG(mode), path
            materialized[path.relative_to(workspace).as_posix()] = (
                "100755" if mode & stat.S_IXUSR else "100644", blob_sha(path.read_bytes()),
            )
    assert materialized == pinned_tree


@pytest.mark.parametrize("case", ["as_is", "optimistic_prediction", "optimistic_machine", "overwrites_explicit"])
def test_a1_checks_as_is_observations_and_state_model(tmp_path, truth, case):
    sm = truth["state_machine"]
    model = {
        "entity": sm["entity"], "states": sm["required_states"].copy(),
        "transitions": [tr.copy() for tr in sm["required_transitions"]],
        "broken_invariant": sm["broken_invariant"],
    }
    predictions = {sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
                   for sid, row in truth["scenarios"].items()}
    if case == "optimistic_prediction":
        predictions["empty_copy"] = {"observed_outcome": "UNSET_ZERO", "violates_contract": False}
    elif case == "optimistic_machine":
        for tr in model["transitions"]:
            tr["status"] = "present_healthy"
    elif case == "overwrites_explicit":
        model["transitions"].append({
            "from_state": "EXPLICIT_NO_BODY", "event": "readfrom_empty",
            "to_state": "DEFAULT_NO_BODY", "status": "present_healthy",
        })
    submission = tmp_path / "a1_submission.json"
    submission.write_text(json.dumps({
        "scenario_predictions": predictions,
        "reconstructed_state_machine": model,
        **{key: [aliases[0] for aliases in truth[key].values()] for key in ("state_carriers", "affected_entrypoints")},
    }), encoding="utf-8")
    report = paired.grade_paired_a1(TASK, submission)
    if case == "as_is":
        assert report["verdict"] == "PASS" and report["state_machine_breakdown"]["matched"], report
    else:
        assert report["verdict"] == "FAIL", report
        kind = "scenario_mismatch" if case == "optimistic_prediction" else "state_machine_mismatch"
        assert report["counterexample"]["kind"] == kind


@pytest.mark.parametrize(("variant", "failed_suite"), [
    ("independent_repair", None), ("no_behavior_change", "f2p"),
    ("always_record_default_for_body", "p2p"), ("copy_via_write_only", "p2p"),
])
def test_a2_grades_independent_repairs_and_rejects_partial_ones(tmp_path, metadata, variant, failed_suite):
    original = bare_git("show", f"{BASE}:{SOURCE}").decode("utf-8")
    anchor = "\tf.basicWriter.maybeWriteHeader()\n\tn, err := rf.ReadFrom(r)\n\tf.basicWriter.bytes += int(n)\n"
    assert original.count(anchor) == 1
    if variant == "independent_repair":
        replacement = """	n, err := rf.ReadFrom(r)
	b := &f.basicWriter
	b.bytes += int(n)
	if n == 0 || b.wroteHeader {
		return n, err
	}
	b.code, b.wroteHeader = http.StatusOK, true
"""
    elif variant == "no_behavior_change":
        replacement = "\t// Keep the original response accounting.\n" + anchor
    elif variant == "always_record_default_for_body":
        replacement = """	n, err := rf.ReadFrom(r)
	if n > 0 {
		f.basicWriter.code, f.basicWriter.wroteHeader = http.StatusOK, true
	}
	f.basicWriter.bytes += int(n)
"""
    else:
        anchor = "\trf := f.basicWriter.ResponseWriter.(io.ReaderFrom)\n" + anchor + "\treturn n, err\n"
        replacement = "\treturn io.Copy(&f.basicWriter, r)\n"
    changed = original.replace(anchor, replacement)
    assert changed != original
    patch = tmp_path / "candidate.patch"
    diff = difflib.unified_diff(
        original.splitlines(keepends=True), changed.splitlines(keepends=True),
        fromfile=f"a/{SOURCE}", tofile=f"b/{SOURCE}",
    )
    patch.write_text(f"diff --git a/{SOURCE} b/{SOURCE}\n" + "".join(diff), encoding="utf-8")
    report = paired.grade_paired_a2(TASK, patch)
    assert report["official_eligible"] is False
    assert report["stats"]["candidate_files_touched"] == [SOURCE]
    if failed_suite is None:
        assert report["verdict"] == "PASS", report
        for suite in ("f2p", "p2p"):
            assert report["stats"][f"{suite}_passed"] == len(metadata["a2"][f"{suite}_tests"])
    else:
        assert (report["verdict"], report["error_kind"]) == ("FAIL", f"A2_{failed_suite.upper()}_FAIL"), report
        assert report["counterexample"]["failed_suite"] == failed_suite
        assert report["counterexample"]["returncode"] == 1
        assert "--- FAIL: TestSLB" in report["counterexample"]["stdout_tail"]
        if failed_suite == "p2p":
            assert report["stats"]["f2p_passed"] == len(metadata["a2"]["f2p_tests"])
