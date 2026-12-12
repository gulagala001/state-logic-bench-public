"""Two upstream timer failures can mask one another in a live dashboard."""

import json
import subprocess
from pathlib import Path

import pytest

from slb.v2.track_a_paired import export_paired_a_task, grade_paired_a2, verify_paired_a_ground_truth


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_1/a31_go_bubbles_timer_lifecycle"
META = json.loads((TASK / "task.json").read_text())


def test_pinned_timer_and_combined_production_repair(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True, timeout=30).strip()

    git("clone", "--no-local", str(TASK / "repo_bare"), ".")
    assert git("rev-list", "--all") == META["base_commit"]
    assert git("rev-parse", "HEAD:timer/timer.go") == "163a14af2810b42e8e6cd3a0356eef2ba7f52544"
    assert (tmp_path / "LICENSE").is_file()
    git("apply", str(TASK / "ground_truth.patch"))
    assert git("diff", "--name-only") == "timer/timer.go"
    assert git("hash-object", "timer/timer.go") == "471feb58879f677378146d01ba90208449647d81"


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_timer_blind_export(part, tmp_path):
    export_paired_a_task(TASK, tmp_path, part=part)
    public = {"task_public.json", part.lower() + "_prompt.md", "workspace"}
    if part == "A1":
        public.update({"a1_schema.json", "a1_scenarios.json"})
    assert {p.name for p in tmp_path.iterdir()} == public
    assert not (tmp_path / "workspace/proof").exists()
    prompt = (tmp_path / (part.lower() + "_prompt.md")).read_text()
    assert not any(word in prompt for word in ("m.tag", "#922", "#1012", "timer/timer.go"))


def test_three_tree_replay_and_repair():
    result = verify_paired_a_ground_truth(TASK)
    assert result["verified"], result
    a1, a2 = result["a1"], result["a2"]
    assert (a1["violations"], a1["non_violations"]) == (6, 4)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    assert a1["base_outcomes"]["lag"] == "TWO_LEFT"
    assert a1["fixed_outcomes"]["lag"] == "THREE_LEFT"
    assert len(a2["base_f2p_results"]) == 6
    assert all(x["status"] == "FAIL" and x["returncode"] == 1 for x in a2["base_f2p_results"].values())
    assert a2["base_p2p_passed"] and a2["gt_p2p_passed"] and a2["gt_f2p_passed"]


def test_only_fixing_start_still_loses_time(tmp_path):
    # Recreate the intermediate #922 tree, before the delayed-tick fix.
    partial = tmp_path / "start_only.patch"
    patch = (TASK / "ground_truth.patch").read_text()
    partial.write_text(patch[:patch.index("@@ -160,")] + patch[patch.index("@@ -202,"):].replace("+212,", "+211,"))
    report = grade_paired_a2(TASK, partial)
    assert report["verdict"] == "FAIL" and report["counterexample"]["failed_suite"] == "f2p", report
    assert report["counterexample"]["returncode"] == 1
    assert report["coverage"] == [] and report["stats"]["f2p_passed"] == 4
    evidence = report["stats"]["selector_outcomes"]
    assert {s for s, result in evidence["f2p"].items() if result == "FAIL"} == {
        "proof/clock_test.go::TestLateReplay", "proof/clock_test.go::TestPrematureAlarm",
    }
    assert evidence["p2p"] == dict.fromkeys(META["a2"]["p2p_tests"], "NOT_RUN")


@pytest.mark.parametrize(
    ("expired", "should_pass"),
    [
        # Moving the guard to Update is valid. Returning a no-op command is too.
        ("return m.startStop(true)", True),
        ("return func() tea.Msg { return nil }", True),
        ("m.Timeout = m.Interval; return nil", False),
        ("return m.tick()", False),
        ("return func() tea.Msg { return TimeoutMsg{ID: m.id} }", False),
        ("return func() tea.Msg { return StartStopMsg{running: true} }", False),
    ],
)
def test_expired_start_judges_dashboard_effects(tmp_path, expired, should_pass):
    """Controls and direct mutations distinguish a no-op from a restart."""
    def run(*args, **kwargs):
        return subprocess.run(args, cwd=tmp_path, capture_output=True, text=True, timeout=90, **kwargs)

    run("git", "clone", "--no-local", str(TASK / "repo_bare"), ".", check=True)
    run("git", "apply", str(TASK / "ground_truth.patch"), str(TASK / "test.patch"), check=True)
    src = tmp_path / "timer/timer.go"
    code = src.read_text().replace("if m.running == msg.running {", "if m.Timedout() || m.running == msg.running {")
    guard = "if v && m.Timedout() {\n\t\treturn nil\n\t}"
    assert guard in code
    code = code.replace(guard, "")
    call = "func (m *Model) Start() tea.Cmd {"
    assert call in code
    src.write_text(code.replace(call, call + "\n if m.Timedout() { " + expired + " }"))
    result = run("go", "test", "-mod=vendor", "-count=1", "./proof")
    log = result.stdout + result.stderr
    if should_pass:
        assert result.returncode == 0, log
    else:
        assert result.returncode == 1 and "--- FAIL: TestExpiredStart " in log, log
