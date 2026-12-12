"""Offline evidence checks with synthetic submissions; no vault or Docker required."""

from dataclasses import replace
from pathlib import Path
import sys

import pytest


@pytest.fixture
def replay(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import regrade_v3_delta as v

    cfg = v.SuiteRunConfig(v.ROOT / "examples/tasks_v3_0", tmp_path, snapshot_path=v.DELTA, tracks=("B", "C"))
    items, _, _ = v._discover_scheduled_items(cfg)
    item = next(i for i in items if i.task_id.startswith("c30_py_"))
    old = dict(track=item.track, task_id=item.task_id, task_format=item.task_format, language=item.language,
               content_sha256=item.content_sha256, profile="sequential", program_profile=item.profile,
               submission_sha256="a" * 64, origin_date=item.origin_date, family=item.family, tier=item.tier,
               quadrant=item.quadrant, score=1, verdict="PASS", termination_reason="COMPLETED",
               official_eligible=False, isolation_mode="official_isolated_docker", coverage=["SAMPLED(1)"],
               runner_meta={"contestant_outcome": "OK"})
    job = v.Job(item, tmp_path, None, old, Path("model/C_functional/test.report.json"), {"from_revision": 1})
    info = {"grader_image_id": "sha256:" + "1" * 64, "worker_sha256": {"C": v.worker_hash("C")}}
    info.update(protocols={"model": "digest"}, jobs={str(job.key): job.evidence})
    source = tmp_path / v.SOURCE / "model"
    source.mkdir(parents=True)
    (source / "protocol.json").write_text("{}")
    old["runner_meta"].update(token_usage={"total_tokens": 100}, contestant_wall_seconds=4,
                              regraded_from="original", grader_image_id="old", original_sha256="legacy")
    siblings = [dict(old, program_profile=p, runner_meta={"contestant_outcome": "OK"})
                for p in ("concurrent", "crash_recovery")]
    monkeypatch.setattr(v, "load_grades", lambda run: [siblings[0], old, siblings[1]])
    monkeypatch.setattr(v, "validate_invocations", lambda *args: {})

    def score(protocol, grades, delta, parents, *, tool_policy):
        first, target, last = grades
        assert first is siblings[0] and last is siblings[1]
        if target is not old:
            assert target["runner_meta"] == {"contestant_outcome": "OK", "contestant_wall_seconds": 4,
                                             "token_usage": {"total_tokens": 100}}
            assert target["verifier_revision"] == 2
        code = "".join(r["verdict"][0] for r in grades)
        return dict(id="model", seconds=4, tokens=100, tokenItems=1, officialEligible=False,
                    outcomes={item.task_id: code})

    monkeypatch.setattr(v, "score_run", score)
    dest = tmp_path / "new"
    grade = dict(old, verifier_revision=2)
    grade.pop("runner_meta")
    return v, job, info, dest, grade


def generate(replay, **second):
    v, job, info, dest, grade = replay
    results = iter([grade, dict(grade, **second)])

    def run(item, artifact, digest, sandbox, eligible, *, seed):
        assert not eligible and sandbox.is_official_isolation
        assert sandbox.image == info["grader_image_id"] and digest == job.old["submission_sha256"]
        return next(results)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(v, "_regrade_saved", run)
        v.execute(dest, [job], info)
        with pytest.raises(FileExistsError):
            v.execute(dest, [job], info)


def test_two_complete_replays_are_mandatory(replay):
    v, job, info, dest, _ = replay
    generate(replay, wall_seconds=123.5)
    assert v.verify(dest, [job], info) == {
        "pairs": 1, "unstable": [], "changed": [], "needs_review": [],
        "raw_joint_sensitivity": [{"lost": 0, "gained": 0}] * 2,
    }
    with pytest.raises(ValueError, match="plan changed"):
        v.verify(dest, [job], dict(info, grader_image_id="other"))
    path = dest / "1" / job.key
    path.write_text("{}")
    with pytest.raises(ValueError, match="Changed replay report"):
        v.verify(dest, [job], info)
    path.unlink()
    with pytest.raises(ValueError, match="coverage incomplete"):
        v.verify(dest, [job], info)


@pytest.mark.parametrize("field,value", [("official_eligible", True), ("content_sha256", "x"),
    ("submission_sha256", "y"), ("program_profile", "concurrent"), ("verifier_revision", 1),
    ("verifier_revision", True), ("verifier_revision", 3), ("runner_meta", {}), ("policy_overridden", True)])
def test_consistent_manifest_cannot_override_grading_contract(replay, field, value):
    v, job, info, dest, _ = replay
    generate(replay, **{field: value})
    with pytest.raises(ValueError, match="mismatch"):
        v.verify(dest, [job], info)


def test_changed_verdict_at_startup_is_not_a_business_counterexample(replay):
    v, job, info, dest, _ = replay
    generate(replay, score=0, coverage=[], verdict="FAIL", termination_reason="COUNTEREXAMPLE_FOUND",
             error="Service did not become ready at /health")
    result = v.verify(dest, [job], info)
    assert result["changed"] == result["unstable"] == result["needs_review"] == [str(job.key)]
    assert result["raw_joint_sensitivity"] == [{"lost": 0, "gained": 0}, {"lost": 1, "gained": 0}]
    assert job.old["runner_meta"]["grader_image_id"] == "old"
    assert job.old["verdict"] == "PASS" and "verifier_revision" not in job.old


def test_failed_sibling_prevents_double_counting_a_joint_loss(replay):
    v, job, info, dest, _ = replay
    v.load_grades(None)[0].update(verdict="FAIL")
    generate(replay, score=0, verdict="FAIL", termination_reason="COUNTEREXAMPLE_FOUND", coverage=[],
             details={"checkpoints": ["created"]}, error="approval accepted after expiry")
    result = v.verify(dest, [job], info)
    assert result["changed"] == [str(job.key)]
    assert result["raw_joint_sensitivity"] == [{"lost": 0, "gained": 0}] * 2


def test_interrupted_pass_is_not_scored_as_a_loss(replay):
    v, job, info, dest, _ = replay
    generate(replay, score=0, verdict="INCONCLUSIVE", termination_reason="INFRA_ERROR", coverage=[])
    result = v.verify(dest, [job], info)
    assert result["raw_joint_sensitivity"] is None and result["needs_review"] == [str(job.key)]


def test_control_is_all_models_for_one_task_and_never_a_score(replay, monkeypatch):
    v, job, info, dest, grade = replay
    peer = replace(job, key=Path("other") / job.key.relative_to("model"))
    full = dict(info, protocols={"model": "a", "other": "b"})
    with pytest.raises(ValueError, match="entire cohort"):
        v.serial_control([job], full, job.item.task_id)
    both, control = v.serial_control([peer, job], full, job.item.task_id)
    assert both == [peer, job] and len(control["jobs"]) == 2
    assert "serial_control" not in full
    selected, info = v.serial_control([job], info, job.item.task_id)
    monkeypatch.setattr(v, "joint_impact", lambda *args: pytest.fail("control must not be scored"))
    generate((v, job, info, dest, grade))
    assert "raw_joint_sensitivity" not in v.verify(dest, selected, info)
    with pytest.raises(ValueError, match="plan changed"):
        v.verify(dest, selected, replay[2])
    with pytest.raises(ValueError, match="planned cohort"):
        v.verify(dest, selected * 2, info)


def test_cli_blocks_unstable_or_changed_cohort_even_if_review_is_empty(replay, monkeypatch):
    v, job, info, dest, _ = replay
    monkeypatch.setattr(sys, "argv", ["regrade", "--verify", "v2027.03.0_replay_synthetic"])
    monkeypatch.setattr(v, "plan", lambda vault: ([job], info))
    for key in ("unstable", "changed", "needs_review"):
        audit = {"unstable": [], "changed": [], "needs_review": [], key: [str(job.key)]}
        monkeypatch.setattr(v, "verify", lambda *args: audit)
        with pytest.raises(SystemExit, match="Review required"):
            v.main()


def test_inconclusive_grade_cannot_skip_revision_binding(replay):
    v, job, info, dest, _ = replay
    generate(replay, verdict="INCONCLUSIVE", score=0, coverage=[], termination_reason="INFRA_ERROR",
             verifier_revision=3)
    with pytest.raises(ValueError, match="mismatch"):
        v.verify(dest, [job], info)


def test_identical_failed_restarts_still_require_review(replay):
    v, job, info, dest, grade = replay
    grade.update(verdict="FAIL", score=0, coverage=[], termination_reason="COUNTEREXAMPLE_FOUND",
                 details={"checkpoints": ["initial"]}, error="Service did not become ready at /health")
    generate(replay)
    result = v.verify(dest, [job], info)
    assert not result["unstable"] and result["needs_review"] == [str(job.key)]


@pytest.mark.parametrize("kind,review", [("STARTUP_FAILED", True), ("BUILD_FAILED", True),
                                         ("BEHAVIOR_FAILED", False), ("UNKNOWN", True)])
def test_structured_failure_kinds_do_not_depend_on_diagnostic_wording(replay, kind, review):
    v, *_ = replay
    assert v.needs_review(dict(track="C", verdict="FAIL", termination_reason="COUNTEREXAMPLE_FOUND",
                               error_kind=kind, error="changed wording", details={"checkpoints": ["before"]})) is review
