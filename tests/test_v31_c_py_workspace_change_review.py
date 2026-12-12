"""Run real editor processes and distinguish review semantics from restart durability."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from slb.program_services import get_program_service
from slb.sandbox import SandboxConfig, check_docker_available
from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, summarize_reports
from slb.v2.track_c_program import (
    ProgramServiceTaskBundle, export_program_service_task, grade_program_service_task,
)


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_1/c31_py_workspace_change_review"
COVERAGE = {
    "functional": "SAMPLED(6)",
    "concurrent": "CONCURRENT_SAMPLED(4,max_in_flight=8)",
    "crash_recovery": "CRASH_RECOVERY(3/3)",
}
CRASH = ("selective_history", "interrupted_apply", "interrupted_undo")
REFERENCES = ("reference_a", "reference_b")


def test_registry_and_public_export(tmp_path):
    bundle = ProgramServiceTaskBundle.load(TASK)
    assert bundle.task_id == TASK.name
    assert bundle.required_profiles == tuple(COVERAGE)
    assert get_program_service(bundle.program_service_spec).crash_scenarios == CRASH
    export_program_service_task(TASK, tmp_path)
    assert {p.name for p in tmp_path.iterdir()} == {"main.py", "review.py", "intent.md", "task_public.json"}
    assert json.loads((tmp_path / "task_public.json").read_text()) == bundle.public_metadata()
    for p in ["main.py", "review.py"]:
        assert (tmp_path / p).read_bytes() == (TASK / "starter" / p).read_bytes()


@pytest.fixture(scope="module")
def docker():
    sandbox = SandboxConfig(mode="docker", image="slb-multilang:2027")
    if os.environ.get("SLB_REQUIRE_DOCKER_E2E") != "1":
        available, info = check_docker_available(sandbox)
        if not available:
            pytest.skip(f"Docker unavailable: {info}")
        if subprocess.run([sandbox.docker_bin, "image", "inspect", sandbox.image],
                          capture_output=True, timeout=5).returncode:
            pytest.skip("multilang image unavailable")
    return sandbox


def _check(candidate, profile, sandbox=None):
    report = grade_program_service_task(TASK, candidate, profile=profile, sandbox=sandbox)
    assert report["verdict"] == "PASS" and report["score"] == 1, report
    assert report["coverage"] == [COVERAGE[profile]]
    assert report["verifier_revision"] == (2 if profile == "functional" else 1)
    assert report["official_eligible"] is (sandbox is not None)
    if profile == "crash_recovery":
        assert report["details"]["checkpoints"] == list(CRASH)
        events = report["details"]["interruptions"]
        assert [[e["signal"] for e in events[key]] for key in CRASH] == [
            ["SIGKILL", "SIGKILL"], ["SIGKILL"], ["SIGKILL"],
        ]
    return report


@pytest.mark.parametrize("reference", REFERENCES)
@pytest.mark.parametrize("profile", COVERAGE)
def test_both_references(reference, profile):
    _check(TASK / reference, profile)


@pytest.mark.parametrize("reference", REFERENCES)
@pytest.mark.parametrize("profile", COVERAGE)
def test_both_references_in_docker(reference, profile, docker):
    _check(TASK / reference, profile, docker)


def _failure(candidate, profile, reason):
    report = grade_program_service_task(TASK, candidate, profile=profile)
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        "FAIL", 0, "COUNTEREXAMPLE_FOUND",
    ), report
    assert reason in report.get("error", ""), report
    return report


def _mutant(tmp_path, reference, old, new):
    out = tmp_path / reference
    shutil.copytree(TASK / reference, out)
    path = out / "review.py"
    text = path.read_text()
    assert text.count(old) == 1
    path.write_text(text.replace(old, new))
    return out


def test_starter_misplaces_second_replacement():
    _failure(TASK / "starter", "functional", "incorrect preview text")


@pytest.mark.parametrize("selection", [
    pytest.param('e["group"] == groups[0]', id="first-only"),
    pytest.param('e["group"] == groups[-1]', id="last-only"),
    pytest.param('len(chosen) > 1 or e["group"] in chosen', id="all-on-multiselect"),
])
def test_success_must_publish_exactly_the_selected_groups(tmp_path, selection):
    broken = _mutant(tmp_path, "reference_a", 'if e["group"] in chosen]',
                     f'if {selection}]')
    _failure(broken, "functional", "incomplete multi-group apply: working tree differs")


def test_refusing_a_valid_multi_group_selection_is_not_safe(tmp_path):
    broken = _mutant(tmp_path, "reference_b", "if not chosen or chosen -",
                     "if len(chosen) != 1 or chosen -")
    _failure(broken, "functional", "apply bundle: expected success=True")


def test_files_survive_but_pending_reviews_are_lost(tmp_path):
    # A common near miss: restore applied edits, but treat unaccepted proposals
    # as disposable UI state. Neither profile without a restart can detect this.
    old = "self.data = json.loads(self.image.read_bytes())"
    broken = _mutant(tmp_path, "reference_a", old, old + """
            self.data["reviews"] = {k: v for k, v in self.data["reviews"].items() if v["state"] != "pending"}""")
    functional = _check(broken, "functional")
    concurrent = _check(broken, "concurrent")
    report = _failure(broken, "crash_recovery", "restart lost acknowledged edits or preview")
    assert report["coverage"] == ["CRASH_RECOVERY(0/3)"]
    assert "expected review history" in report["error"]
    joint = summarize_reports([functional, concurrent, report], track_c_joint_profiles=DEFAULT_TRACK_C_JOINT_PROFILES)
    assert joint["tracks"]["C"]["full_snapshot"]["verdict_counts"]["FAIL"] == 1


def test_restoring_the_whole_file_discards_unrelated_user_changes(tmp_path):
    old = 'review["state"] = "undone"'
    broken = _mutant(tmp_path, "reference_a", old, old + """
            for path, original in review["base"].items():
                if any(path == p for p, *_ in review["inverse"]):
                    data["docs"][path] = [[c, None] for c in original]""")
    _failure(broken, "functional", "out-of-order undo changed independent text")


def test_checking_only_the_selected_range_misses_a_stale_preview(tmp_path):
    broken = _mutant(tmp_path, "reference_b", "if files[p] != base[p]:",
                     'if files[p][e["start"]:e["end"]] != base[p][e["start"]:e["end"]]:')
    _failure(broken, "functional", "apply pending: expected success=False")
