"""Certification, isolation, and grading checks for the paired Starlette task."""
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

from slb.v2.track_a_paired import export_paired_a_task, grade_paired_a1, grade_paired_a2

TASK_ID = "a21_oss_starlette_request_stream_close"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
BASE = "7cb2f09c1858ea1400afbd355a900ce14d720533"
MERGE = "ff5b4df55ac4ac625582ecc446c850200c91ae64"
TREE = "d10c8a90f74300c090f374c8dc4e84739c045f5b"
SOURCES = ["starlette/middleware/base.py", "starlette/requests.py"]
HIDDEN_TEST = "tests/test_slb_request_stream_close.py"
ENTITY = "request_body_reader"
ALIASES = {
    "state_carriers": {
        "receive_callback": "`starlette/requests.py::Request._receive`",
        "stream_consumed": "./starlette/requests.py:Request._stream_consumed",
        "body_cache": "requests.Request._body",
        "client_disconnected": "_is_disconnected",
        "forwarded_body_complete": "starlette.middleware.base._CachedRequest._wrapped_rcv_consumed",
        "forwarded_disconnect": "base.py::_CachedRequest._wrapped_rcv_disconnected",
    },
    "affected_entrypoints": {
        "iterate_request": "`requests.py::Request.stream()`",
        "buffer_request": "starlette.requests.Request.body",
        "parse_request_form": "`starlette/requests.py:Request.form()`",
        "forward_request": "base._CachedRequest.wrapped_receive",
        "enter_middleware": "starlette/middleware/base.py::BaseHTTPMiddleware.__call__",
    },
}


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def metadata():
    return read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def truth(metadata):
    return read_json(TASK / metadata["a1"]["ground_truth_path"])


def git(*args: str) -> bytes:
    return subprocess.check_output(
        ["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=20,
    )


@pytest.fixture(scope="module")
def pinned_tree():
    tree = {}
    for record in git("ls-tree", "-rtz", "--full-tree", BASE).split(b"\0"):
        if record:
            info, path = record.split(b"\t", 1)
            mode, kind, oid = info.decode("ascii").split()
            assert kind in {"blob", "tree"}, path
            tree[path.decode("utf-8")] = (mode, oid if kind == "blob" else "")
    return tree


def workspace_tree(workspace: Path) -> dict:
    tree = {}
    for path in workspace.rglob("*"):
        rel = path.relative_to(workspace).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            tree[rel] = ("040000", "")
        else:
            assert stat.S_ISREG(mode), rel
            data = path.read_bytes()
            blob = f"blob {len(data)}\0".encode("ascii") + data
            tree[rel] = ("100755" if mode & stat.S_IXUSR else "100644", hashlib.sha1(blob).hexdigest())
    return tree


def test_pinned_bare_repository_and_provenance(metadata, pinned_tree):
    assert metadata["task_format"] == "v2_paired_a"
    assert metadata["track"] == "A" and metadata["supported_parts"] == ["A1", "A2"]
    assert metadata["task_id"] == TASK_ID and metadata["base_commit"] == BASE
    assert metadata["origin_date"] == "2026-10-05" and metadata["family"] == "oss_starlette_request_stream_close"
    assert metadata["quadrant"] == "business_collab_server" and metadata["tier"] == 3
    assert metadata["private_anchor"] is False
    assert metadata["repo_bare_path"] == "repo_bare"
    provenance = metadata["provenance"]
    assert provenance["base_commit"] == BASE and provenance["merge_commit"] == MERGE
    assert (provenance["license"], provenance["license_path"]) == ("BSD-3-Clause", "LICENSE.md")
    assert git("rev-parse", "--is-bare-repository", "--is-shallow-repository").splitlines() == [b"true", b"true"]
    assert git("rev-parse", "HEAD", "HEAD^{tree}").decode().splitlines() == [BASE, TREE]
    assert git("rev-list", "--all").decode().splitlines() == [BASE]
    assert git("remote") == b""
    repo = TASK / "repo_bare"
    for name in ("alternates", "http-alternates"):
        assert not (repo / "objects" / "info" / name).exists()
    # Ref walking alone would not catch accidentally shipped unreachable commits or blobs.
    objects = git("cat-file", "--batch-all-objects", "--batch-check=%(objectname)").decode().splitlines()
    reachable = git("rev-list", "--objects", BASE).decode().splitlines()
    assert set(objects) == {line.split(" ", 1)[0] for line in reachable}
    git("fsck", "--full", "--strict")
    assert pinned_tree["LICENSE.md"] == ("100644", "d16a60ec5b9963ef86b35a52ac92227014618e6c")
    assert all(source in pinned_tree for source in SOURCES)
    assert HIDDEN_TEST not in pinned_tree


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_only_public_assets_and_exact_pinned_tree(tmp_path, metadata, truth, pinned_tree, part):
    out = tmp_path / part
    export_paired_a_task(TASK, out, part=part)
    prompt_name = f"{part.lower()}_prompt.md"
    public_files = {prompt_name, "task_public.json"}
    if part == "A1":
        public_files |= {"a1_scenarios.json", "a1_schema.json"}
    assert {p.name for p in out.iterdir()} == public_files | {"workspace"}
    assert not any(p.is_symlink() for p in out.iterdir())
    assert workspace_tree(out / "workspace") == pinned_tree
    assert read_json(out / "task_public.json") == {
        "task_format": "v2_paired_a", "task_id": TASK_ID, "base_commit": BASE,
        "track": part, "part": part,
        **{key: metadata[key] for key in ("origin_date", "family", "tier", "quadrant")},
    }
    provenance = metadata["provenance"]
    private_markers = {
        "task.json", metadata["repo_bare_path"], MERGE, HIDDEN_TEST, Path(HIDDEN_TEST).name,
        metadata["a1"]["ground_truth_path"], metadata["a1"]["runner_path"],
        metadata["a2"]["ground_truth_patch_path"], metadata["a2"]["test_patch_path"],
        *metadata["a2"]["f2p_tests"], *metadata["a2"]["p2p_tests"],
        *(value for key, value in provenance.items() if key.endswith("_url") or key == "fix_commit"),
        *provenance.get("related_issue_urls", []),
        *(f"#{provenance[key]}" for key in ("upstream_pr", "upstream_issue") if provenance.get(key)),
    }
    for name in public_files:
        public_text = (out / name).read_text(encoding="utf-8").casefold()
        for marker in private_markers - {None, ""}:
            assert marker.casefold() not in public_text, (name, marker)
        if name != "task_public.json":
            assert (out / name).read_bytes() == (TASK / name).read_bytes()

    if part == "A1":
        scenarios = read_json(out / "a1_scenarios.json")
        assert set(scenarios) == {"outcome_tokens", "scenarios", "state_machine_spec"}
        assert all(set(row) == {"id", "description"} for row in scenarios["scenarios"])
        ids = [row["id"] for row in scenarios["scenarios"]]
        assert len(ids) == 9 and set(ids) == truth["scenarios"].keys()
        spec = scenarios["state_machine_spec"]
        assert set(spec) == {"entity", "state_vocabulary", "event_vocabulary", "invariant_vocabulary"}
        assert spec["entity"] == truth["state_machine"]["entity"] == ENTITY
        schema = read_json(out / "a1_schema.json")
        assert set(schema["required"]) == {"scenario_predictions", *ALIASES, "reconstructed_state_machine"}
        assert schema["properties"]["scenario_predictions"]["required"] == ids
        machine = schema["properties"]["reconstructed_state_machine"]
        assert set(machine["required"]) == {"entity", "states", "transitions", "broken_invariant"}
        assert machine["properties"]["entity"] == {"const": ENTITY}


def test_a2_prompt_is_symptom_only():
    prompt = (TASK / "a2_prompt.md").read_text(encoding="utf-8").casefold()
    assert all(word in prompt for word in ("asgi", "middleware", "garbage collection", "early response", "disconnect"))
    for spoiler in (
        *SOURCES, "starlette.requests", "starlette.middleware", "_cachedrequest", "basehttpmiddleware",
        "wrapped_receive", "_wrapped_rc", "_stream_consumed", "_is_disconnected", "_receive", "_body", "_get_form",
        "request.stream", "request.body", "request.form", "__anext__", "aclose", "aclosing", "async generator",
        "request_body_reader", "reconstructed_state_machine", "a1_", "github.com",
    ):
        assert spoiler not in prompt, spoiler
    assert not re.search(r"\b\w+\.py\b|\b\w+\(\)", prompt)


def test_a2_patch_scopes(metadata):
    for key, paths in (("ground_truth_patch_path", SOURCES), ("test_patch_path", [HIDDEN_TEST])):
        patch = (TASK / metadata["a2"][key]).read_text(encoding="utf-8")
        headers = [line for line in patch.splitlines() if line.startswith("diff --git ")]
        assert sorted(headers) == [f"diff --git a/{path} b/{path}" for path in paths]


def test_verify_a_gt_cli_certifies_both_parts(metadata, truth):
    result = subprocess.run(
        [sys.executable, "-m", "slb.cli", "verify-a-gt", "--task", str(TASK)],
        capture_output=True, text=True, timeout=150,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    cert = json.loads(result.stdout)
    assert cert["task_id"] == TASK_ID and cert["base_commit"] == BASE
    assert cert["verified"] is cert["a1_certified"] is cert["a2_certified"] is True, cert
    a1, a2 = cert["a1"], cert["a2"]
    cases = truth["scenarios"]
    for phase in ("base", "fixed"):
        assert a1[f"{phase}_outcomes"] == {sid: row[f"{phase}_outcome"] for sid, row in cases.items()}
    assert len(cases) == 9
    assert (a1["violations"], a1["non_violations"]) == (4, 5)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    for gate in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"):
        assert a2[gate] is True, a2
    f2p, p2p = (metadata["a2"][f"{kind}_tests"] for kind in ("f2p", "p2p"))
    assert len(set(f2p)) == len(f2p) >= 4 and len(set(p2p)) == len(p2p) >= 4
    assert set(f2p).isdisjoint(p2p)
    assert all(selector.startswith(f"{HIDDEN_TEST}::test_") for selector in f2p + p2p)
    assert a2["fixed_verdict"] == "PASS" and set(a2["base_f2p_results"]) == set(f2p)
    for case in a2["base_f2p_results"].values():
        assert (case["status"], case["returncode"]) == ("FAIL", 1), case


@pytest.fixture
def submission(truth):
    machine = truth["state_machine"]
    for section, groups in ALIASES.items():
        assert groups.keys() == truth[section].keys()
    return {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        **{section: list(groups.values()) for section, groups in ALIASES.items()},
        "reconstructed_state_machine": {
            "entity": machine["entity"],
            "states": machine["required_states"].copy(),
            "transitions": [row.copy() for row in machine["required_transitions"]],
            "broken_invariant": machine["broken_invariant"],
        },
    }


def grade_a1(tmp_path: Path, submission: dict, verdict: str) -> dict:
    path = tmp_path / "a1_submission.json"
    path.write_text(json.dumps(submission), encoding="utf-8")
    report = grade_paired_a1(TASK, path)
    assert (report["task_id"], report["track"], report["verdict"]) == (TASK_ID, "A1", verdict), report
    return report


def test_a1_accepts_as_is_reconstruction_with_qualified_aliases(tmp_path, submission):
    transitions = submission["reconstructed_state_machine"]["transitions"]
    assert all(edge["from_state"] != edge["to_state"] for edge in transitions)
    assert sum(edge["status"] == "missing_recovery" for edge in transitions) >= 2
    report = grade_a1(tmp_path, submission, "PASS")
    assert report["counterexample"] is None and report["state_machine_breakdown"]["matched"]
    assert report["coverage"] == ["A1_CERTIFIED(pos=4,neg=5,unknown_excluded=0,sm_reconstructed=true)"]


def test_a1_rejects_repaired_predictions_even_with_correct_state_machine(tmp_path, submission, truth):
    submission["scenario_predictions"] = {
        sid: {"observed_outcome": row["fixed_outcome"], "violates_contract": False}
        for sid, row in truth["scenarios"].items()
    }
    report = grade_a1(tmp_path, submission, "FAIL")
    assert report["counterexample"]["kind"] == "scenario_mismatch"
    assert report["counterexample"]["matches"] == {"observed_outcome": False, "violates_contract": False}
    assert report["state_machine_breakdown"]["matched"]


@pytest.mark.parametrize("mutation", ["omit", "optimistic", "contradictory", "wrong_invariant"])
def test_a1_rejects_incorrect_state_machine_even_with_correct_predictions(tmp_path, submission, metadata, mutation):
    machine = submission["reconstructed_state_machine"]
    missing, forbidden = [], []
    if mutation == "wrong_invariant":
        scenarios = read_json(TASK / metadata["a1"]["scenarios_path"])
        alternatives = scenarios["state_machine_spec"]["invariant_vocabulary"]
        machine["broken_invariant"] = next(
            invariant for invariant in alternatives if invariant != machine["broken_invariant"]
        )
    else:
        transitions = machine["transitions"]
        edge = next(row for row in transitions if row["status"] == "missing_recovery")
        edge_key = [edge[k] for k in ("from_state", "event", "to_state", "status")]
        if mutation != "contradictory":
            transitions.remove(edge)
            missing.append(edge_key)
        if mutation != "omit":
            transitions.append({**edge, "status": "present_healthy"})
            forbidden.append([*edge_key[:-1], "present_healthy"])
    report = grade_a1(tmp_path, submission, "FAIL")
    assert all(row["matched"] for row in report["scenario_breakdown"].values())
    expected_ce = {
        "kind": "state_machine_mismatch", "missing_states": [], "missing_transitions": missing,
        "forbidden_transitions_present": forbidden, "invariant_matched": mutation != "wrong_invariant",
        "matched": False,
    }
    if mutation == "contradictory":
        expected_ce["conflicting_transition_statuses"] = [edge_key[:-1]]
    assert report["counterexample"] == expected_ce


def test_a1_requires_reconstructed_state_machine(tmp_path, submission):
    del submission["reconstructed_state_machine"]
    report = grade_a1(tmp_path, submission, "INVALID")
    assert report["error_kind"] == "INVALID_A1_SUBMISSION"


@pytest.mark.parametrize(
    "section,group", [(section, group) for section, groups in ALIASES.items() for group in groups],
)
def test_a1_rejects_missing_symbol_group(tmp_path, submission, section, group):
    submission[section].remove(ALIASES[section][group])
    report = grade_a1(tmp_path, submission, "FAIL")
    assert report["counterexample"] == {
        "kind": "missing_equivalence_group", "section": section, "group_id": group,
    }


def test_a2_accepts_reference_repair(metadata):
    report = grade_paired_a2(TASK, TASK / metadata["a2"]["ground_truth_patch_path"])
    assert (report["task_id"], report["track"], report["verdict"]) == (TASK_ID, "A2", "PASS"), report
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False  # Trusted host-local regression test.
    assert report["stats"]["candidate_files_touched"] == SOURCES
    assert report["stats"]["base_commit"] == BASE
    for kind in ("f2p", "p2p"):
        count = len(metadata["a2"][f"{kind}_tests"])
        assert report["stats"][f"{kind}_total"] == report["stats"][f"{kind}_passed"] == count
        assert f"A2_{kind.upper()}({count}/{count})" in report["coverage"]


def test_a2_rejects_empty_patch(tmp_path):
    candidate = tmp_path / "empty.patch"
    candidate.write_bytes(b"")
    report = grade_paired_a2(TASK, candidate)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", "EMPTY_CANDIDATE_PATCH"), report


@pytest.mark.parametrize("target", [HIDDEN_TEST, "tests/test_requests.py", "pyproject.toml"])
def test_a2_rejects_protected_file_edit(tmp_path, metadata, pinned_tree, target):
    header = f"diff --git a/{target} b/{target}\n"
    if target in pinned_tree:
        before = git("show", f"{BASE}:{target}").decode("utf-8").splitlines(keepends=True)
        old_name = f"a/{target}"
    else:
        assert target == HIDDEN_TEST
        before, old_name = [], "/dev/null"
        header += "new file mode 100644\n"
    edit = header + "".join(difflib.unified_diff(
        before, ["# Candidate harness edit\n", *before], old_name, f"b/{target}",
    ))
    repair = (TASK / metadata["a2"]["ground_truth_patch_path"]).read_text(encoding="utf-8")
    candidate = tmp_path / "protected.patch"
    candidate.write_text(repair + edit, encoding="utf-8")
    report = grade_paired_a2(TASK, candidate)
    assert (report["verdict"], report["error_kind"]) == ("INVALID", "INVALID_CANDIDATE_PATCH"), report
    assert target in report["error_message"], report
