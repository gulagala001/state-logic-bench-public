"""Offline certification, exports, and paired scoring for async-task #108."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from slb.scoring import summarize_reports
from slb.v2 import track_a_paired as paired

TASK_ID = "a22_oss_async_task_waker_vtable_identity"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_2" / TASK_ID
BASE = "f98b30bb047426104c23b81e1c2fa083b177a567"
MERGE = "41fd3359c75e221bd8b187a8ee361aa309c1714c"
FIXED_BLOB = "c3361dd0789e44934ac522492a7fdfc9f1d2067f"
SOURCE = "src/raw.rs"
INJECTED = "tests/slb_waker_identity.rs"
HIDDEN = TASK / "hidden_tests" / "waker_identity.rs"
RUSTC_TEST = [
    "python", "-m", "slb.track_a.rustc_test", "--crate-name", "async_task",
    "--edition", "2021", "--cfg", 'feature="std"',
]


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def bare_git(*args: str) -> bytes:
    return subprocess.check_output(["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=20)


def blob_sha(content: bytes) -> str:
    return hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()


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


def test_repo_bundle_preserves_upstream_commit_and_source_only_fix(metadata, pinned_tree):
    assert (metadata["base_commit"], metadata["language"], metadata["origin_date"]) == (
        BASE, "rust", "2026-11-14",
    )
    provenance = metadata["provenance"]
    assert provenance == {
        "kind": "real_oss_pr",
        "upstream_repo": "smol-rs/async-task",
        "upstream_pr": 108,
        "upstream_title": "Fix task waker vtable identity",
        "upstream_url": "https://github.com/smol-rs/async-task/pull/108",
        "merged_at": "2026-11-14T10:43:38Z",
        "base_commit": BASE,
        "merge_commit": MERGE,
        "license": "Apache-2.0 OR MIT",
        "license_paths": ["LICENSE-APACHE", "LICENSE-MIT"],
        "production_files": [SOURCE],
    }
    assert set(provenance["license_paths"]) <= pinned_tree.keys()
    assert b'license = "Apache-2.0 OR MIT"' in bare_git("show", f"{BASE}:Cargo.toml")
    assert not list((TASK / "repo_bare" / "refs").rglob(".gitkeep"))
    assert bare_git("rev-parse", "--is-bare-repository").strip() == b"true"
    assert bare_git("symbolic-ref", "HEAD").strip() == b"refs/heads/base"
    assert bare_git("show-ref").splitlines() == [f"{BASE} refs/heads/base".encode("ascii")]
    commits = [row.split()[0] for row in bare_git(
        "cat-file", "--batch-all-objects", "--batch-check",
    ).splitlines() if row.split()[1] == b"commit"]
    assert commits == [BASE.encode("ascii")]
    bare_git("fsck", "--full")
    patch = (TASK / "ground_truth.patch").read_text(encoding="utf-8")
    assert re.findall(r"^diff --git (.*)$", patch, re.MULTILINE) == [f"a/{SOURCE} b/{SOURCE}"]
    assert metadata["a2"]["test_command"] == RUSTC_TEST
    f2p = metadata["a2"]["f2p_tests"]
    p2p = metadata["a2"]["p2p_tests"]
    assert (len(f2p), len(p2p), len(set(f2p + p2p))) == (4, 6, 10)
    assert set(f2p + p2p) == {
        f"{INJECTED}::{name}"
        for name in re.findall(r"^#\[test\]\nfn (\w+)\(", HIDDEN.read_text(), re.MULTILINE)
    }


def test_verify_a_gt_cli_certifies_both_parts(metadata, truth):
    run = subprocess.run(
        [sys.executable, "-m", "slb.cli", "verify-a-gt", "--task", str(TASK)],
        capture_output=True, text=True, timeout=90,
    )
    assert run.returncode == 0, (run.stdout, run.stderr)
    cert = json.loads(run.stdout)
    assert all(cert[gate] is True for gate in ("verified", "a1_certified", "a2_certified")), cert
    assert (cert["task_id"], cert["base_commit"]) == (TASK_ID, BASE)
    a1 = cert["a1"]
    assert (a1["violations"], a1["non_violations"]) == (3, 3)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {
            sid: row[f"{version}_outcome"] for sid, row in truth["scenarios"].items()
        }
    a2 = cert["a2"]
    assert all(a2[gate] is True for gate in (
        "base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed",
    )), a2
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    assert all(row["status"] == "FAIL" for row in a2["base_f2p_results"].values())


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_public_export_is_exact_upstream_base_without_private_assets(tmp_path, metadata, pinned_tree, part):
    out = tmp_path / "public"
    paired.export_paired_a_task(TASK, out, part=part)
    prompt = f"{part.lower()}_prompt.md"
    public = {"task_public.json", prompt}
    if part == "A1":
        public |= {"a1_scenarios.json", "a1_schema.json"}
    assert {path.name for path in out.iterdir()} == public | {"workspace"}
    assert not any(path.is_symlink() for path in out.rglob("*"))
    for filename in public - {"task_public.json"}:
        assert (out / filename).read_bytes() == (TASK / filename).read_bytes()
    assert read_json(out / "task_public.json") == {
        "part": part, "track": part,
        **{key: metadata[key] for key in (
            "task_format", "task_id", "base_commit", "origin_date", "family", "tier", "quadrant", "language",
        )},
    }
    private = (
        "provenance", "repo_bare", "hidden_tests", "a1_ground_truth.json", "a1_runner.py",
        "ground_truth.patch", "test.patch", "base_outcome", "fixed_outcome", "required_transitions",
        "forbidden_transitions", '"broken_invariant": "same_task_wakers_compare_equal"', INJECTED,
        MERGE, FIXED_BLOB, metadata["provenance"]["upstream_url"],
    )
    for filename in public:
        text = (out / filename).read_text(encoding="utf-8").casefold()
        assert not any(secret.casefold() in text for secret in private), filename
    prompt_text = (out / prompt).read_text(encoding="utf-8")
    assert not re.search(r"#108\b|src/|\.rs\b|RawTask|RawWaker|Header::|clone_waker|set_canceled|poll_task", prompt_text)
    if part == "A1":
        scenarios = read_json(out / "a1_scenarios.json")
        assert set(scenarios) == {"outcome_tokens", "scenarios", "state_machine_spec"}
        assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
        assert "reconstructed_state_machine" in read_json(out / "a1_schema.json")["required"]

    ws = out / "workspace"
    materialized = {}
    for path in ws.rglob("*"):
        if not path.is_dir():
            mode = path.stat().st_mode
            assert stat.S_ISREG(mode), path
            materialized[path.relative_to(ws).as_posix()] = (
                "100755" if mode & stat.S_IXUSR else "100644", blob_sha(path.read_bytes()),
            )
    assert materialized == pinned_tree


def test_starter_fails_on_the_identity_assertions_and_upstream_fix_passes(tmp_path, metadata):
    out = tmp_path / "public"
    paired.export_paired_a_task(TASK, out, part="A2")
    workspace = out / "workspace"

    def apply(name):
        subprocess.run(["git", "apply", str(TASK / name)], cwd=workspace, check=True, timeout=10)

    apply("test.patch")
    assert (workspace / INJECTED).read_bytes() == HIDDEN.read_bytes()
    f2p = metadata["a2"]["f2p_tests"]
    p2p = metadata["a2"]["p2p_tests"]
    expected = {sel.split("::", 1)[1]: "FAILED" for sel in f2p}
    expected.update({sel.split("::", 1)[1]: "ok" for sel in p2p})
    for fixed in (False, True):
        if fixed:
            apply("ground_truth.patch")
            assert blob_sha((workspace / SOURCE).read_bytes()) == FIXED_BLOB
        run = subprocess.run(
            [sys.executable, *RUSTC_TEST[1:], *f2p, *p2p], cwd=workspace, capture_output=True,
            text=True, timeout=20,
        )
        assert run.returncode == (0 if fixed else 101), (run.stdout, run.stderr)
        rows = re.findall(r"^test (\w+) \.\.\. (ok|FAILED|ignored)$", run.stdout, flags=re.MULTILINE)
        assert len(rows) == len(expected), run.stdout
        assert dict(rows) == (dict.fromkeys(expected, "ok") if fixed else expected), run.stdout
        if not fixed:
            assert "next poll versus previous poll's clone: forward comparison" in run.stdout
            assert "refresh queued a poll without a readiness event" in run.stdout


def grade_a1(tmp_path, truth, *, optimistic=False):
    machine = truth["state_machine"]
    transitions = machine["required_transitions"]
    if optimistic:
        transitions = [{**row, "status": "present_healthy"} for row in transitions]
    submission = {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        "state_carriers": [aliases[0] for aliases in truth["state_carriers"].values()],
        "affected_entrypoints": [aliases[0] for aliases in truth["affected_entrypoints"].values()],
        "reconstructed_state_machine": {
            "entity": machine["entity"], "states": machine["required_states"], "transitions": transitions,
            "broken_invariant": machine["broken_invariant"],
        },
    }
    path = tmp_path / "submission.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    return paired.grade_paired_a1(TASK, path)


def test_paired_score_requires_the_as_is_model_and_a_working_repair(tmp_path, metadata, truth):
    diagnosis = grade_a1(tmp_path, truth)
    optimistic = grade_a1(tmp_path, truth, optimistic=True)
    assert diagnosis["verdict"] == "PASS" and diagnosis["state_machine_breakdown"]["matched"] is True
    assert optimistic["verdict"] == "FAIL" and optimistic["counterexample"]["kind"] == "state_machine_mismatch"

    repair = paired.grade_paired_a2(TASK, TASK / "ground_truth.patch")
    assert repair["verdict"] == "PASS", repair
    assert repair["stats"]["candidate_files_touched"] == [SOURCE]
    assert repair["isolation_mode"] == "trusted_local_subprocess" and repair["official_eligible"] is False
    for gate in ("f2p", "p2p"):
        assert repair["stats"][f"{gate}_passed"] == len(metadata["a2"][f"{gate}_tests"])

    empty = tmp_path / "empty.patch"
    empty.touch()
    no_repair = paired.grade_paired_a2(TASK, empty)
    assert (no_repair["verdict"], no_repair["error_kind"]) == ("FAIL", "EMPTY_CANDIDATE_PATCH")
    for a1, a2, pass_both in ((diagnosis, repair, True), (optimistic, repair, False), (diagnosis, no_repair, False)):
        tracks = summarize_reports([a1, a2], track_a_joint=True, knowledge_cutoff="2026-10-01")["tracks"]
        joint = tracks["A"]
        assert joint["aggregation_mode"] == "joint_all_parts"
        assert joint["by_part"] == {"A1": tracks["A1"], "A2": tracks["A2"]}
        results = joint["families"][0]["tasks"][0]
        assert results["joint_pass"] is pass_both
        assert (results["a1_verdict"], results["a2_verdict"]) == (a1["verdict"], a2["verdict"])
        assert joint["post_cutoff"] == joint["full_snapshot"]


@pytest.mark.parametrize("candidate", ["comment_only", "leaks_owned_context", "balanced_owned_context"])
def test_a2_distinguishes_identity_and_ownership_regressions(tmp_path, metadata, candidate):
    original = bare_git("show", f"{BASE}:{SOURCE}").decode("utf-8")
    anchor = "let waker = ManuallyDrop::new(Waker::from_raw(RawWaker::new(ptr, &Self::RAW_WAKER_VTABLE)));"
    assert original.count(anchor) == 1
    if candidate == "comment_only":
        changed = original.replace(anchor, anchor + " // Poll with the task waker.")
    elif candidate == "leaks_owned_context":
        changed = original.replace(anchor, "let waker = ManuallyDrop::new(Waker::from_raw(Header::clone_waker(ptr)));")
    else:
        # Independently use an owned waker and balance its reference after polling.
        changed = original.replace(anchor, "let waker = Waker::from_raw(Header::clone_waker(ptr));")
        changed = changed.replace("use core::mem::{self, ManuallyDrop};", "use core::mem;")
        changed = changed.replace("        mem::forget(guard);", "        drop(waker);\n        mem::forget(guard);")
    patch = tmp_path / "candidate.patch"
    diff = difflib.unified_diff(
        original.splitlines(keepends=True), changed.splitlines(keepends=True),
        fromfile=f"a/{SOURCE}", tofile=f"b/{SOURCE}",
    )
    patch.write_text(f"diff --git a/{SOURCE} b/{SOURCE}\n" + "".join(diff), encoding="utf-8")
    report = paired.grade_paired_a2(TASK, patch)
    if candidate == "balanced_owned_context":
        assert report["verdict"] == "PASS", report
        for gate in ("f2p", "p2p"):
            assert report["stats"][f"{gate}_passed"] == len(metadata["a2"][f"{gate}_tests"])
        return
    suite = "f2p" if candidate == "comment_only" else "p2p"
    assert (report["verdict"], report["error_kind"]) == ("FAIL", f"A2_{suite.upper()}_FAIL"), report
    assert report["counterexample"]["failed_suite"] == suite
    assert " ... FAILED" in report["counterexample"]["stdout_tail"]
    if suite == "p2p":
        assert report["stats"]["f2p_passed"] == len(metadata["a2"]["f2p_tests"])
