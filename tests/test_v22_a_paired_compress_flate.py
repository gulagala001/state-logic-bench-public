"""Offline provenance, export, and grading checks for the paired flate task."""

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

from slb.v2 import track_a_paired as paired

TASK_ID = "a22_oss_compress_flate_closed_writer"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_2" / TASK_ID
BASE = "1c8882a50c53c25dbdd8dd87575d5b85890fc898"
MERGE = "639b9d2f1a0a12de2b6c2537ae4e34b538cb059b"
FIXED_BLOB = "fdb59153902862c6c439ecb54fb51ef1e595cdd4"
SOURCE = "flate/deflate.go"
HIDDEN_TEST = "flate/slb_closed_writer_test.go"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def git(*args):
    return subprocess.check_output(["git", "-C", str(TASK / "repo_bare"), *args], timeout=20)


def blob_sha(raw):
    return hashlib.sha1(f"blob {len(raw)}\0".encode("ascii") + raw).hexdigest()


def apply(workspace, name):
    subprocess.run(["git", "apply", str(TASK / name)], cwd=workspace, check=True, timeout=10)


@pytest.fixture(scope="module")
def metadata():
    return read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth():
    return read_json(TASK / "a1_ground_truth.json")


@pytest.fixture(scope="module")
def pinned_tree():
    entries = {}
    for record in git("ls-tree", "-rz", BASE).split(b"\0"):
        if record:
            info, path = record.split(b"\t", 1)
            mode, kind, oid = info.decode("ascii").split()
            assert kind == "blob" and mode in {"100644", "100755"}, record
            entries[path.decode("utf-8")] = (mode, oid)
    return entries


def test_bundle_pins_one_authentic_shallow_commit(metadata, pinned_tree):
    assert (metadata["base_commit"], metadata["language"], metadata["origin_date"]) == (
        BASE, "go", "2026-11-26",
    )
    pr = metadata["provenance"]
    assert (pr["upstream_repo"], pr["upstream_pr"], pr["license"]) == (
        "klauspost/compress", 1359, "BSD-3-Clause",
    )
    assert (pr["base_commit"], pr["merge_commit"], pr["production_files"]) == (BASE, MERGE, [SOURCE])
    assert pr["merged_at"] == "2026-11-26T15:12:32Z"
    assert pr["license_path"] in pinned_tree
    assert git("show", f"{BASE}:go.mod").splitlines()[:3] == [
        b"module github.com/klauspost/compress", b"", b"go 1.25",
    ]
    repo = TASK / "repo_bare"
    assert git("rev-parse", "--is-shallow-repository").strip() == b"true"
    assert (repo / "shallow").read_text().splitlines() == [BASE]
    assert git("symbolic-ref", "HEAD").strip() == b"refs/heads/base"
    assert git("show-ref").splitlines() == [f"{BASE} refs/heads/base".encode("ascii")]
    assert not list((repo / "refs").rglob(".gitkeep"))
    assert not (repo / "objects/info/alternates").exists()
    assert len(list((repo / "objects/pack").glob("*.pack"))) == 1
    commits = [row.split()[0].decode("ascii") for row in
               git("cat-file", "--batch-all-objects", "--batch-check").splitlines()
               if row.split()[1] == b"commit"]
    assert commits == [BASE]
    assert not git("fsck", "--full").strip()

    assert HIDDEN_TEST not in pinned_tree
    for patch, path in (("ground_truth.patch", SOURCE), ("test.patch", HIDDEN_TEST)):
        headers = re.findall(r"^diff --git .*$", (TASK / patch).read_text(), re.MULTILINE)
        assert headers == [f"diff --git a/{path} b/{path}"]
    a2 = metadata["a2"]
    assert a2["test_command"] == ["go", "test"]
    assert len(set(a2["f2p_tests"])) == len(a2["f2p_tests"]) >= 4
    assert len(set(a2["p2p_tests"])) == len(a2["p2p_tests"]) >= 5
    assert not set(a2["f2p_tests"]) & set(a2["p2p_tests"])
    for selector in a2["f2p_tests"] + a2["p2p_tests"]:
        assert re.fullmatch(rf"{re.escape(HIDDEN_TEST)}::TestSLB\w+", selector)


def test_ground_truth_certifies_both_parts(metadata, truth):
    cert = paired.verify_paired_a_ground_truth(TASK)
    assert cert["verified"] and cert["a1_certified"] and cert["a2_certified"], cert
    assert (cert["task_id"], cert["base_commit"]) == (TASK_ID, BASE)
    a1 = cert["a1"]
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {
            sid: row[f"{version}_outcome"] for sid, row in truth["scenarios"].items()
        }
    flips = {sid for sid in a1["base_outcomes"] if a1["base_outcomes"][sid] != a1["fixed_outcomes"][sid]}
    assert flips == {sid for sid, row in truth["scenarios"].items() if row["violates_contract"]}
    assert (a1["violations"], a1["non_violations"]) == (4, 4)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    a2 = cert["a2"]
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    assert all((row["status"], row["returncode"]) == ("FAIL", 1) for row in a2["base_f2p_results"].values())


def test_go_tests_really_run_offline_on_base_and_fix(tmp_path, metadata):
    out = tmp_path / "export"
    paired.export_paired_a_task(TASK, out, part="A2")
    workspace = out / "workspace"
    apply(workspace, "test.patch")
    env = {
        **os.environ, "GOENV": "off", "GOFLAGS": "", "GOWORK": "off",
        "GOPROXY": "off", "GOSUMDB": "off", "GOTOOLCHAIN": "local",
        "GOMODCACHE": str(tmp_path / "empty-modcache"),
    }
    # Check individual native results, not merely whether the grader sees rc=1.
    expected_base = {
        sel.split("::", 1)[1]: status
        for suite, status in (("f2p", "FAIL"), ("p2p", "PASS"))
        for sel in metadata["a2"][f"{suite}_tests"]
    }
    pattern = "^(?:" + "|".join(expected_base) + ")$"
    for fixed in (False, True):
        if fixed:
            apply(workspace, "ground_truth.patch")
            assert blob_sha((workspace / SOURCE).read_bytes()) == FIXED_BLOB
        run = subprocess.run(
            ["go", "test", "-count=1", "-v", "-run", pattern, "./flate"],
            cwd=workspace, env=env, capture_output=True, text=True, timeout=60,
        )
        assert run.returncode == (0 if fixed else 1), (run.stdout, run.stderr)
        rows = re.findall(r"^--- (PASS|FAIL|SKIP): (\w+) \(", run.stdout, flags=re.MULTILINE)
        expected = dict.fromkeys(expected_base, "PASS") if fixed else expected_base
        assert len(rows) == len(expected) and {name: status for status, name in rows} == expected, run.stdout


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_is_exact_base_and_contains_no_private_assets(tmp_path, metadata, pinned_tree, part):
    out = tmp_path / part.lower()
    paired.export_paired_a_task(TASK, out, part=part)
    prompt = f"{part.lower()}_prompt.md"
    public = {prompt, "task_public.json"}
    if part == "A1":
        public |= {"a1_scenarios.json", "a1_schema.json"}
    assert {entry.name for entry in out.iterdir()} == public | {"workspace"}
    assert not any(path.is_symlink() for path in out.rglob("*"))
    for name in public - {"task_public.json"}:
        assert (out / name).read_bytes() == (TASK / name).read_bytes()
    assert read_json(out / "task_public.json") == {
        "part": part, "track": part,
        **{key: metadata[key] for key in (
            "task_format", "task_id", "base_commit", "origin_date", "family", "tier", "quadrant", "language",
        )},
    }
    private = {
        "provenance", "ground_truth.patch", "test.patch", "a1_ground_truth.json", "a1_runner.py",
        "repo_bare", MERGE, "#1359", metadata["provenance"]["upstream_url"], HIDDEN_TEST,
        "f2p_tests", "p2p_tests", "base_outcome", "fixed_outcome", "required_transitions",
        "forbidden_transitions",
    }
    for name in public:
        text = (out / name).read_text(encoding="utf-8").casefold()
        assert not any(secret.casefold() in text for secret in private), name
    if part == "A1":
        assert "reconstructed_state_machine" in read_json(out / "a1_schema.json")["required"]
    ws = out / "workspace"
    materialized = {}
    for file in (p for p in ws.rglob("*") if not p.is_dir()):
        mode = file.stat().st_mode
        assert stat.S_ISREG(mode), file
        materialized[file.relative_to(ws).as_posix()] = (
            "100755" if mode & stat.S_IXUSR else "100644", blob_sha(file.read_bytes()),
        )
    assert materialized == pinned_tree


def test_prompts_do_not_expose_upstream_or_patch_internals():
    for name in ("a1_prompt.md", "a2_prompt.md"):
        text = (TASK / name).read_text(encoding="utf-8")
        assert not re.search(r"\b[0-9a-f]{7,40}\b|#1359|github\.com|\.go[:`\s]", text)
        for spoiler in ("errWriterClosed", "d.err", "d.w", "writeStoredHeader", "syncFlush", "reset(nil)"):
            assert spoiler not in text
    a2 = (TASK / "a2_prompt.md").read_text(encoding="utf-8")
    assert all(term in a2 for term in ("flate.Writer", "Close", "Write", "Flush", "Reset"))


@pytest.mark.parametrize("case", ["as_is", "optimistic_prediction", "optimistic_machine", "contradictory_edge"])
def test_a1_grades_as_is_not_intended_contract(tmp_path, truth, case):
    machine = truth["state_machine"]
    answers = {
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
    transitions = answers["reconstructed_state_machine"]["transitions"]
    if case == "optimistic_prediction":
        sid = "terminal_error_then_write"
        answers["scenario_predictions"][sid] = {
            "observed_outcome": truth["scenarios"][sid]["fixed_outcome"], "violates_contract": False,
        }
    elif case == "optimistic_machine":
        for row in transitions:
            row["status"] = "present_healthy"
    elif case == "contradictory_edge":
        transitions.append(machine["forbidden_transitions"][0])
    path = tmp_path / "a1_submission.json"
    path.write_text(json.dumps(answers), encoding="utf-8")
    report = paired.grade_paired_a1(TASK, path)
    if case == "as_is":
        assert report["verdict"] == "PASS", report
        assert report["state_machine_breakdown"]["matched"] is True
    else:
        assert report["verdict"] == "FAIL", report
        expected = "scenario_mismatch" if case == "optimistic_prediction" else "state_machine_mismatch"
        assert report["counterexample"]["kind"] == expected, report


def make_patch(path, before, after):
    diff = difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{SOURCE}", tofile=f"b/{SOURCE}",
    )
    path.write_text(f"diff --git a/{SOURCE} b/{SOURCE}\n" + "".join(diff), encoding="utf-8")
    return path


def replace_once(text, old, new):
    assert text.count(old) == 1
    return text.replace(old, new, 1)


def independent_repair(original):
    # Represent closure separately from the operation error; centralize release on
    # return from finalization rather than adding it to each error branch.
    changed = replace_once(original, "\tclosing       bool // sync is from close, so no more data follows\n",
                           "\tclosing       bool // sync is from close, so no more data follows\n\tclosed        bool\n")
    changed = replace_once(changed, "\td.closing = false\n", "\td.closing = false\n\td.closed = false\n")
    changed = replace_once(changed, "\tif d.err != nil {\n\t\treturn 0, d.err\n\t}\n\tn = len(b)",
                           "\tif d.closed {\n\t\treturn 0, io.ErrClosedPipe\n\t}\n"
                           "\tif d.err != nil {\n\t\treturn 0, d.err\n\t}\n\tn = len(b)")
    changed = replace_once(changed, "func (d *compressor) syncFlush() error {\n\td.sync = true\n"
                           "\tif d.err != nil {\n\t\treturn d.err\n\t}\n",
                           "func (d *compressor) syncFlush() error {\n"
                           "\tif d.closed {\n\t\treturn io.ErrClosedPipe\n\t}\n"
                           "\tif d.err != nil {\n\t\treturn d.err\n\t}\n\td.sync = true\n")
    start = changed.index("func (d *compressor) close() error {")
    end = changed.index("\n// NewWriter ", start)
    return changed[:start] + """func (d *compressor) close() error {
	if d.closed {
		return nil
	}
	defer d.w.reset(nil)
	if d.err != nil {
		return d.err
	}
	d.sync, d.closing = true, true
	d.step(d)
	if d.err == nil {
		d.w.writeStoredHeader(0, true)
		d.w.flush()
		d.err = d.w.err
	}
	d.closed = d.err == nil
	return d.err
}

""".rstrip("\n") + "\n" + changed[end:]


@pytest.mark.parametrize("repair", ["upstream", "independent"])
def test_a2_accepts_distinct_correct_repairs(tmp_path, metadata, repair):
    patch = TASK / "ground_truth.patch"
    if repair == "independent":
        before = git("show", f"{BASE}:{SOURCE}").decode()
        patch = make_patch(tmp_path / "independent.patch", before, independent_repair(before))
    report = paired.grade_paired_a2(TASK, patch)
    assert report["verdict"] == "PASS", report
    assert report["official_eligible"] is False
    assert report["stats"]["candidate_files_touched"] == [SOURCE]
    for suite in ("f2p", "p2p"):
        assert report["stats"][f"{suite}_passed"] == len(metadata["a2"][f"{suite}_tests"])


@pytest.mark.parametrize("bad_fix", ["no_behavior_change", "closed_only", "flush_is_a_noop"])
def test_a2_rejects_incomplete_or_regressing_repairs(tmp_path, bad_fix):
    original = git("show", f"{BASE}:{SOURCE}").decode()
    suite = "f2p"
    if bad_fix == "no_behavior_change":
        mutated = replace_once(original, "// Close flushes and closes the writer.",
                               "// Close finishes the compressed stream.")
    elif bad_fix == "closed_only":
        mutated = replace_once(independent_repair(original), "\t\td.err = d.w.err\n\t}\n\td.closed",
                               "\t\tif d.w.err != nil {\n\t\t\treturn d.w.err\n\t\t}\n\t}\n\td.closed")
    else:
        correct = independent_repair(original)
        start = correct.index("func (d *compressor) syncFlush() error {")
        end = correct.index("\nfunc (d *compressor) init(", start)
        skip_flush = "func (d *compressor) syncFlush() error {\n\tif d.closed {\n\t\treturn io.ErrClosedPipe\n\t}\n\treturn d.err\n}\n"
        mutated = correct[:start] + skip_flush + correct[end:]
        suite = "p2p"
    patch = make_patch(tmp_path / "bad.patch", original, mutated)
    report = paired.grade_paired_a2(TASK, patch)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", f"A2_{suite.upper()}_FAIL"), report
    counterexample = report["counterexample"]
    assert counterexample["failed_suite"] == suite
    assert counterexample["returncode"] == 1
    combined_diag = f"{report.get('error_message', '')}\n{counterexample.get('reason', '')}\n{counterexample['stdout_tail']}"
    if bad_fix == "closed_only":
        assert "TestSLBTerminalCloseErrorIsSticky" in combined_diag
        assert "--- PASS: TestSLBRepeatCloseAfterSuccess (" in counterexample["stdout_tail"]
        assert "FAIL\tgithub.com/klauspost/compress/flate" in counterexample["stdout_tail"]
    elif suite == "p2p":
        assert "TestSLBFlushKeepsStreamOpen" in combined_diag
    else:
        assert "--- FAIL: TestSLB" in counterexample["stdout_tail"] or "failed go test(s)" in combined_diag
