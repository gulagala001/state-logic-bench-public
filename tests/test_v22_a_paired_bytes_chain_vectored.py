"""Offline provenance, certification, export, and grading checks for bytes #872."""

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

from slb.v2 import track_a_paired as paired

TASK_ID = "a22_oss_bytes_chain_chunks_vectored"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_2" / TASK_ID
BASE = "f2cf483f13c9956a0f24ce2b7527f2318b0c8a2c"
MERGE = "847ea1b51a48da779fd4ce3d79583764243e5fc4"
FIXED_BLOB = "b05fbc2661b96dc12a5ca1d9ac22659050e2d3f0"
SOURCE = "src/buf/chain.rs"
HIDDEN_TEST = "tests/test_slb_chain_vectored.rs"
RUSTC_TEST = [
    "python", "-m", "slb.track_a.rustc_test", "--crate-name", "bytes",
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


def test_bundle_pins_only_the_real_base(metadata):
    assert (metadata["base_commit"], metadata["language"], metadata["origin_date"]) == (
        BASE, "rust", "2026-11-17",
    )
    assert metadata["a2"]["test_command"] == RUSTC_TEST
    provenance = metadata["provenance"]
    assert (provenance["upstream_repo"], provenance["upstream_pr"], provenance["license"]) == (
        "tokio-rs/bytes", 872, "MIT",
    )
    assert (provenance["base_commit"], provenance["merge_commit"], provenance["production_files"]) == (
        BASE, MERGE, [SOURCE],
    )
    assert not (TASK / "repo_bare" / "refs" / ".gitkeep").exists()
    assert bare_git("rev-parse", "--is-shallow-repository").strip() == b"true"
    assert bare_git("show-ref").splitlines() == [f"{BASE} refs/heads/base".encode("ascii")]
    assert bare_git("symbolic-ref", "HEAD").strip() == b"refs/heads/base"
    commits = [
        row for row in bare_git("cat-file", "--batch-all-objects", "--batch-check").splitlines()
        if row.split()[1] == b"commit"
    ]
    assert [row.split()[0].decode("ascii") for row in commits] == [BASE]
    bare_git("fsck", "--full")
    for suite, minimum in (("f2p", 3), ("p2p", 5)):
        selectors = metadata["a2"][f"{suite}_tests"]
        assert len(set(selectors)) == len(selectors) >= minimum
        assert all(re.fullmatch(rf"{re.escape(HIDDEN_TEST)}::[a-z][a-z0-9_]*", sel) for sel in selectors)
    assert not set(metadata["a2"]["f2p_tests"]) & set(metadata["a2"]["p2p_tests"])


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
    flips = {sid for sid in a1["base_outcomes"] if a1["base_outcomes"][sid] != a1["fixed_outcomes"][sid]}
    assert flips == {sid for sid, row in truth["scenarios"].items() if row["violates_contract"]}
    assert a1["violations"] >= 3 and a1["non_violations"] >= 3
    assert 6 <= a1["violations"] + a1["non_violations"] <= 8
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")

    a2 = cert["a2"]
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    assert all(row["status"] == "FAIL" for row in a2["base_f2p_results"].values())


@pytest.fixture
def workspace(tmp_path):
    out = tmp_path / "a2"
    paired.export_paired_a_task(TASK, out, part="A2")
    return out / "workspace"


def test_executed_rust_tests_are_red_on_base_and_green_on_upstream_fix(workspace, metadata):
    def apply(name):
        subprocess.run(["git", "apply", str(TASK / name)], cwd=workspace, check=True, timeout=10)

    apply("test.patch")
    selectors = metadata["a2"]["f2p_tests"] + metadata["a2"]["p2p_tests"]
    expected_red = {
        sel.split("::", 1)[1]: status
        for suite, status in (("f2p", "FAILED"), ("p2p", "ok"))
        for sel in metadata["a2"][f"{suite}_tests"]
    }
    for version in ("base", "fixed"):
        if version == "fixed":
            apply("ground_truth.patch")
            assert blob_sha((workspace / SOURCE).read_bytes()) == FIXED_BLOB
        run = subprocess.run(
            [sys.executable, *RUSTC_TEST[1:], *selectors], cwd=workspace, capture_output=True,
            text=True, timeout=15,
        )
        assert (run.returncode == 0) == (version == "fixed"), (run.stdout, run.stderr)
        rows = re.findall(r"^test (\w+) \.\.\. (FAILED|ok|ignored)$", run.stdout, flags=re.MULTILINE)
        assert len(rows) == len(expected_red), run.stdout
        expected = expected_red if version == "base" else dict.fromkeys(expected_red, "ok")
        assert dict(rows) == expected, run.stdout


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_is_exact_base_and_contains_no_private_assets(tmp_path, metadata, pinned_tree, part):
    out = tmp_path / part.lower()
    paired.export_paired_a_task(TASK, out, part=part)
    prompt = f"{part.lower()}_prompt.md"
    public = {prompt, "task_public.json"}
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
    secrets = {
        "provenance", "ground_truth.patch", "test.patch", "a1_ground_truth.json", "a1_runner.py",
        "repo_bare", MERGE, metadata["provenance"]["upstream_url"], HIDDEN_TEST, "f2p_tests", "p2p_tests",
        "base_outcome", "fixed_outcome", "required_transitions", "forbidden_transitions",
    }
    for filename in public:
        text = (out / filename).read_text(encoding="utf-8").casefold()
        assert not any(secret.casefold() in text for secret in secrets), filename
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


def test_a2_prompt_contains_only_public_api_and_symptoms():
    text = (TASK / "a2_prompt.md").read_text(encoding="utf-8")
    assert all(term in text for term in ("Buf::chain", "chunks_vectored", "advance", "remaining", "prefix"))
    assert not re.search(r"\b(?:src|test|tests)/|\.rs\b|\bself\s*\.\s*[ab]\b", text)
    for spoiler in (
        "first_ref", "last_ref", "a_len", "dst[", "sum(", "sum of", "slot count",
        "implement by", "root cause", "upstream", "#872", "github.com", BASE, MERGE,
        "state_machine", "ground_truth", "test.patch",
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
            "entity": machine["entity"], "states": machine["required_states"].copy(),
            "transitions": [row.copy() for row in machine["required_transitions"]],
            "broken_invariant": machine["broken_invariant"],
        },
    }


@pytest.mark.parametrize("case", ["as_is", "optimistic_prediction", "optimistic_machine", "moves_on_view"])
def test_grade_a1_checks_observations_and_cursor_model(tmp_path, a1_submission, truth, case):
    machine = a1_submission["reconstructed_state_machine"]
    if case == "optimistic_prediction":
        sid = next(sid for sid, row in truth["scenarios"].items() if row["violates_contract"])
        a1_submission["scenario_predictions"][sid] = {
            "observed_outcome": truth["scenarios"][sid]["fixed_outcome"], "violates_contract": False,
        }
    elif case == "optimistic_machine":
        for transition in machine["transitions"]:
            transition["status"] = "present_healthy"
    elif case == "moves_on_view":
        # Even the incorrectly ordered lookahead does not change the cursor.
        machine["transitions"].append(truth["state_machine"]["forbidden_transitions"][1])
    path = tmp_path / "a1_submission.json"
    path.write_text(json.dumps(a1_submission), encoding="utf-8")
    report = paired.grade_paired_a1(TASK, path)
    if case == "as_is":
        assert report["verdict"] == "PASS", report
        assert report["state_machine_breakdown"]["matched"] is True
    else:
        assert report["verdict"] == "FAIL", report
        expected = "scenario_mismatch" if case == "optimistic_prediction" else "state_machine_mismatch"
        assert report["counterexample"]["kind"] == expected, report


def candidate_patch(tmp_path: Path, replacement: str) -> Path:
    original = bare_git("show", f"{BASE}:{SOURCE}").decode("utf-8")
    anchor = "        n += self.b.chunks_vectored(&mut dst[n..]);\n"
    assert original.count(anchor) == 1
    changed = original.replace(anchor, replacement)
    path = tmp_path / "candidate.patch"
    diff = difflib.unified_diff(
        original.splitlines(keepends=True), changed.splitlines(keepends=True),
        fromfile=f"a/{SOURCE}", tofile=f"b/{SOURCE}",
    )
    path.write_text(f"diff --git a/{SOURCE} b/{SOURCE}\n" + "".join(diff), encoding="utf-8")
    return path


@pytest.mark.parametrize("repair", ["upstream", "independent"])
def test_grade_a2_accepts_correct_repairs(tmp_path, metadata, repair):
    patch = TASK / "ground_truth.patch"
    if repair == "independent":
        patch = candidate_patch(tmp_path, """        let mut uncovered = self.a.remaining();
        for slice in &dst[..n] {
            uncovered -= slice.len();
        }
        if uncovered == 0 && n < dst.len() {
            n += self.b.chunks_vectored(&mut dst[n..]);
        }
""")
    report = paired.grade_paired_a2(TASK, patch)
    assert report["verdict"] == "PASS", report
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    assert report["stats"]["candidate_files_touched"] == [SOURCE]
    for suite in ("f2p", "p2p"):
        assert report["stats"][f"{suite}_passed"] == len(metadata["a2"][f"{suite}_tests"])


def test_grade_a2_rejects_empty_patch(tmp_path):
    patch = tmp_path / "empty.patch"
    patch.touch()
    report = paired.grade_paired_a2(TASK, patch)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", "EMPTY_CANDIDATE_PATCH"), report


@pytest.mark.parametrize("bad_fix", ["no_behavior_change", "drop_second_until_first_empty"])
def test_grade_a2_detects_unfixed_behavior_and_regressions(tmp_path, metadata, bad_fix):
    if bad_fix == "no_behavior_change":
        patch = candidate_patch(tmp_path, "        n += self.b.chunks_vectored(&mut dst[n..]); // Extend view.\n")
        suite = "f2p"
    else:
        patch = candidate_patch(tmp_path, """        if self.a.remaining() == 0 {
            n += self.b.chunks_vectored(&mut dst[n..]);
        }
""")
        suite = "p2p"
    report = paired.grade_paired_a2(TASK, patch)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", f"A2_{suite.upper()}_FAIL"), report
    assert report["counterexample"]["failed_suite"] == suite
    assert report["counterexample"]["returncode"] != 0
    assert " ... FAILED" in report["counterexample"]["stdout_tail"]
    if suite == "p2p":
        assert report["stats"]["f2p_passed"] == len(metadata["a2"]["f2p_tests"])
