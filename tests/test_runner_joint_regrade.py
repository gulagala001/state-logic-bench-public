"""Joint Track C cache reuse across per-profile verifier upgrades."""

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from slb.runner import ContestantSpec, SuiteRunConfig, run_benchmark_suite
from slb.v2 import track_c_program

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_0/c30_py_fastapi_agent_approval_gateway"
COVERAGE = {
    "functional": "SAMPLED(1)",
    "concurrent": "CONCURRENT_SAMPLED(1,max_in_flight=2)",
    "crash_recovery": "CRASH_RECOVERY(1/1)",
}


def _reports(root):
    return {
        p: json.loads((root / "reports" / f"C_{p}" / f"{TASK.name}.report.json").read_text())
        for p in COVERAGE
    }


@pytest.fixture
def joint_cache(tmp_path, monkeypatch):
    calls = tmp_path / "calls"
    code = (
        "from pathlib import Path; import sys; "
        "Path(sys.argv[1]).open('a').write('x'); "
        "out = Path(sys.argv[2]); out.mkdir(); (out / 'main.py').write_text('pass')"
    )
    contestant = ContestantSpec(
        command_template=(sys.executable, "-c", code, str(calls), "{output_path}"),
        model="fixture", harness="local",
    )
    source = tmp_path / "source"
    config = SuiteRunConfig(
        tasks_dir=TASK.parent, out_dir=source, tracks=("C",), include_task_ids=(TASK.name,), track_c_joint=True,
    )
    revisions = dict.fromkeys(COVERAGE, 1)
    graded = []

    def evaluate(spec, profile, ctx):
        assert (ctx.candidate_dir / "main.py").read_text() == "pass"
        graded.append(profile)
        if revisions[profile] == 2:
            return {"verdict": "FAIL", "termination_reason": "COUNTEREXAMPLE_FOUND"}
        return {"coverage": [COVERAGE[profile]]}

    monkeypatch.setattr(track_c_program.ProgramServiceTaskBundle, "verifier_revision", lambda self, p: revisions[p])
    monkeypatch.setattr(track_c_program, "_evaluate_profile", evaluate)
    run_benchmark_suite(contestant, config)
    original = _reports(source)
    assert all(r["verdict"] == "PASS" for r in original.values())
    digest = original["functional"]["submission_sha256"]
    assert digest and {r["submission_sha256"] for r in original.values()} == {digest}

    graded.clear()
    return contestant, config, calls, revisions, graded


@pytest.mark.parametrize("external", [False, True], ids=["local", "external"])
@pytest.mark.parametrize("stale", COVERAGE)
def test_joint_regrades_only_changed_profile(tmp_path, joint_cache, stale, external):
    contestant, config, calls, revisions, graded = joint_cache
    source = config.out_dir
    original = _reports(source)
    digest = original["functional"]["submission_sha256"]
    if external:
        config = replace(config, out_dir=tmp_path / "replay", cache_from_dirs=(source,))
    revisions[stale] = 2
    preview = run_benchmark_suite(contestant, replace(config, dry_run=True))
    assert preview["items"][0]["action"] == "REGRADE"
    assert preview["items"][0]["reason"] == "VERIFIER_REVISION"
    assert preview["items"][0]["regrade_profiles"] == [stale]
    assert preview["would_execute_items"] == 0 and not graded
    assert _reports(source) == original
    if external:
        assert not config.out_dir.exists()
    run_benchmark_suite(contestant, config)
    assert calls.read_text() == "x"
    assert graded == [stale]
    for profile, report in _reports(config.out_dir).items():
        assert report["submission_sha256"] == digest
        assert report["verifier_revision"] == revisions[profile]
        assert report["verdict"] == ("FAIL" if profile == stale else "PASS")
        assert report["official_eligible"] is False

    graded.clear()
    run_benchmark_suite(contestant, config)
    assert calls.read_text() == "x"
    assert graded == []
    if external:
        assert _reports(source) == original


@pytest.mark.parametrize("damage", ["missing", "modified", "mode"])
def test_external_joint_regrade_requires_the_original_workspace(tmp_path, joint_cache, damage):
    contestant, config, calls, revisions, graded = joint_cache
    source = config.out_dir
    original = _reports(source)
    workspace = source / "submissions/C_functional" / TASK.name / "workspace"
    main = workspace / "main.py"
    if damage == "missing":
        main.unlink()
        workspace.rmdir()
    elif damage == "modified":
        main.write_text("changed")
    else:
        main.chmod(main.stat().st_mode ^ 0o100)
    revisions["concurrent"] = 2
    replay = replace(config, out_dir=tmp_path / "replay", cache_from_dirs=(source,))
    for dry in (True, False):
        with pytest.raises(ValueError, match="Track C submission"):
            run_benchmark_suite(contestant, replace(replay, dry_run=dry))
        assert not (replay.out_dir / "submissions").exists()
        assert not list(replay.out_dir.rglob("*.report.json"))
    assert not graded and calls.read_text() == "x"
    assert _reports(source) == original


def test_missing_joint_grade_is_not_a_revision_change(joint_cache):
    contestant, config, calls, _, graded = joint_cache
    report = config.out_dir / "reports/C_crash_recovery" / f"{TASK.name}.report.json"
    report.unlink()
    item, = run_benchmark_suite(contestant, replace(config, dry_run=True))["items"]
    assert item["action"] == "REGRADE" and item["reason"] == "MISSING_PROFILE_GRADE"
    assert item["regrade_profiles"] == ["crash_recovery"]
    assert not graded and not report.exists()
    run_benchmark_suite(contestant, config)
    assert graded == ["crash_recovery"] and calls.read_text() == "x"
    assert report.exists()
