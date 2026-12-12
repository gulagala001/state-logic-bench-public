"""Public scorecard checks run from a fresh checkout without the evaluation vault."""

import json
from collections import Counter
from hashlib import sha256
from pathlib import Path

import pytest

from slb.snapshot import load_snapshot

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def export(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import sync_v3_results
    return sync_v3_results


def test_carry_forward_keeps_missing_sources_distinct_from_failures(export):
    previous = {"m": {"c": True, "a": True}, "n": {"c": False, "a": False}}
    tasks = {"c": "C", "a": "A"}
    row = {
        "model": "n", "task_id": "c", "full_local_passed": True,
        "verdicts_all": dict(functional=True, concurrent=True, crash_recovery=True),
    }
    review = {
        "tasks_regraded": ["c", "retired"], "results": [row],
        "missing_submissions": [["m", "c"], ["m", "retired"]],
    }
    rows, counts = export.carry_forward(previous, tasks, review)
    assert rows["m"]["observed"] == rows["m"]["passed"] == 1
    assert rows["m"]["missing"] == ["c"] and rows["m"]["solved"] == ["a"]
    assert rows["n"]["observed"] == 2 and rows["n"]["solved"] == ["c"]
    assert counts == {"retained": 2, "models": 2, "missing": 1, "changed": {"c": 1}}
    with pytest.raises(ValueError, match="Incomplete calibration"):
        export.carry_forward(previous, tasks, {**review, "results": []})
    with pytest.raises(ValueError, match="contradictory"):
        export.carry_forward(previous, tasks, {**review, "missing_submissions": [["n", "c"]]})
    row["verdicts_all"]["concurrent"] = False
    with pytest.raises(ValueError, match="Inconsistent calibration"):
        export.carry_forward(previous, tasks, review)


@pytest.mark.parametrize("folders", [("reports",), ("reports", "adjudication")])
def test_missing_or_partial_offline_corrections_are_rejected(tmp_path, export, folders):
    for folder in folders:
        root = tmp_path / folder / "C_functional"
        root.mkdir(parents=True)
        (root / (export.GATEWAY + ".report.json")).write_text("{}")
    with pytest.raises(ValueError, match="every gateway profile"):
        export.load_grades(tmp_path)


def test_misfiled_b_cannot_bypass_adjudication(tmp_path, export):
    path = tmp_path / "reports/A1/b30_fixture.report.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"track": "B", "task_id": "b30_fixture"}))
    with pytest.raises(ValueError, match="directory"):
        export.load_grades(tmp_path)


@pytest.mark.parametrize(("program", "profile"), [
    ("concurrent", "concurrent"), ("functional", "functional"), ("sequential", "sequential"),
])
def test_c_report_must_match_directory_and_scoring_profile(tmp_path, export, program, profile):
    workspace = tmp_path / "submissions/C_functional/c30_fixture/workspace"
    workspace.mkdir(parents=True)
    path = tmp_path / "reports/C_functional/c30_fixture.report.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "track": "C", "task_id": "c30_fixture", "program_profile": program, "profile": profile,
        "submission_sha256": export._submission_digest(workspace),
    }))
    with pytest.raises(ValueError, match="directory"):
        export.load_grades(tmp_path)


def _historical_run(run, export, *, override=None, revision=1):
    # Bind the review to the actual raw bytes, even when testing an invalid raw revision.
    def write_pair(folder, report, digest):
        key = Path(folder) / (report["task_id"] + ".report.json")
        raw, review = run / "reports" / key, run / "adjudication" / key
        raw.parent.mkdir(parents=True, exist_ok=True)
        review.parent.mkdir(parents=True, exist_ok=True)
        original = dict(report, runner_meta={}, verdict="FAIL")
        if override == (folder, "reports"):
            original["verifier_revision"] = revision
        raw.write_text(json.dumps(original))
        meta = {"original_sha256": sha256(raw.read_bytes()).hexdigest(),
                "regraded_from": str(raw.relative_to(run)), "grader_image_id": "sha256:" + "a" * 64}
        review.write_text(json.dumps(dict(
            report, runner_meta=meta, verdict="PASS", submission_sha256=digest,
            verifier_revision=revision if override == (folder, "adjudication") else 1,
        )))

    for task in ("b30_one", "b30_two"):
        candidate = run / "submissions/B" / task / "solution.py"
        candidate.parent.mkdir(parents=True)
        candidate.write_text("pass")
        write_pair("B", {"track": "B", "task_id": task, "stats": {"seed": 17}}, sha256(candidate.read_bytes()).hexdigest())
    workspace = run / "submissions/C_functional" / export.GATEWAY / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "main.py").write_text("pass")
    digest = export._submission_digest(workspace)
    for program, profile in zip(export.PROFILES, export.DEFAULT_TRACK_C_JOINT_PROFILES, strict=True):
        write_pair(f"C_{program}", {"track": "C", "task_id": export.GATEWAY, "program_profile": program,
                                   "profile": profile, "submission_sha256": digest}, digest)


def test_historical_import_accepts_implicit_and_explicit_revision_one(tmp_path, export):
    _historical_run(tmp_path, export)
    assert [r["verdict"] for r in export.load_grades(tmp_path)] == ["PASS"] * 5


@pytest.mark.parametrize("folder", ["B", "C_concurrent"])
@pytest.mark.parametrize("source", ["reports", "adjudication"])
@pytest.mark.parametrize("revision", [2, True, 1.0, "1", None])
def test_historical_import_rejects_other_revisions(tmp_path, export, folder, source, revision):
    _historical_run(tmp_path, export, override=(folder, source), revision=revision)
    with pytest.raises(ValueError, match="verifier_revision"):
        export.load_grades(tmp_path)


def test_recorded_interruption_requires_the_original_report_and_log(tmp_path, export):
    task = "a30_fixture"
    report = tmp_path / "reports/A1" / (task + ".report.json")
    log = tmp_path / "logs/A1" / (task + ".log")
    for path in (report, log):
        path.parent.mkdir(parents=True)
    log.write_text("interrupted before submission")
    report.write_text(json.dumps({
        "task_id": task, "track": "A1", "verdict": "INCONCLUSIVE", "termination_reason": "INFRA_ERROR",
        "error_kind": "CONTESTANT_HARNESS_ERROR", "runner_meta": {"contestant_outcome": "NONZERO"},
    }))
    (tmp_path / "interruptions.json").write_text(json.dumps([{
        "task_id": task, "track": "A1", "reason": "provider_safety",
        "report_sha256": sha256(report.read_bytes()).hexdigest(),
        "log_sha256": sha256(log.read_bytes()).hexdigest(),
    }]))
    assert export.load_grades(tmp_path)[0]["_reviewed_stop"] == "provider_safety"
    log.write_text("another attempt")
    with pytest.raises(ValueError, match="Interruption does not match"):
        export.load_grades(tmp_path)


def test_reproduction_and_predictions_remain_separate(export):
    repro = {
        "track": "A1", "verdict": "FAIL",
        "coverage": ["A1_REPRO(base=FAIL,fixed=PASS,neutral=FAIL)"],
        "scenario_breakdown": {"a": {"matched": True}, "b": {"matched": False}},
        "repro_breakdown": {"base_status": "FAIL", "fixed_status": "PASS", "neutral_status": "FAIL"},
    }
    invalid = {"track": "A1", "verdict": "INVALID", "coverage": []}
    assert export.a1_observations([repro, invalid]) == {
        "A1Repro": {"passed": 1, "observed": 1}, "A1Scenarios": {"passed": 1, "observed": 2},
    }
    with pytest.raises(ValueError, match="A1 verdict"):
        export.a1_observations([{**repro, "verdict": "PASS"}])
    repro["repro_breakdown"]["neutral_status"] = "PASS"
    with pytest.raises(ValueError, match="proof contradicts"):
        export.a1_observations([repro])


def test_only_complete_runs_enter_paired_comparisons(export):
    current, delta = load_snapshot(export.CURRENT), load_snapshot(export.DELTA)
    tasks = export.task_tracks(delta)
    full = {task: {"A": "PP", "B": "P", "C": "PPP"}[tr] for task, tr in tasks.items()}
    rows = [
        {"id": "m", "outcomes": full, "carry": {"missing": [], "solved": []}},
        {"id": "n", "outcomes": {k: "F" * len(v) for k, v in full.items()}, "carry": None},
    ]
    stats = export.cohort_statistics(rows, current, delta)
    assert list(stats["active"]["intervals"]) == ["m"] and not stats["active"]["pairs"]
    pair, = stats["delta"]["pairs"]
    assert pair["wins_a"] == 12 and pair["wins_b"] == 0
    assert stats["delta"]["intervals"]["m"][1] == 100
    assert rows[1]["carry"] is None
    interrupted = next(task for task, tr in tasks.items() if tr == "A")
    rows[0]["outcomes"][interrupted] = "?P"
    stats = export.cohort_statistics(rows, current, delta)
    assert not stats["active"]["intervals"]
    assert list(stats["delta"]["intervals"]) == ["n"] and not stats["delta"]["pairs"]
    assert set(stats["common"]["tasks"]) == tasks.keys() - {interrupted}
    assert stats["common"]["pairs"][0]["wins_a"] == 11
    retained = export.task_tracks(current).keys() - tasks.keys()
    missing = min(retained)
    rows[1]["carry"] = {"missing": [missing], "solved": []}
    stats = export.cohort_statistics(rows, current, delta)
    assert set(stats["overlap"]["tasks"]) == export.task_tracks(current).keys() - {missing, interrupted}
    assert len(stats["overlap"]["pairs"]) == 1
    assert not stats["active"]["intervals"]


def test_provider_stop_is_unobserved_in_profiles_and_audits(tmp_path, export):
    from slb.profile import build_capability_profile
    from slb.stats import load_cohort_from_dirs

    delta = load_snapshot(export.DELTA)
    task = next(e.task_id for e in delta.entries if e.track == "A1")
    for part in ("A1", "A2"):
        directory = tmp_path / "reports" / part
        directory.mkdir(parents=True)
        report = {"task_id": task, "track": part, "verdict": "PASS", "termination_reason": "COMPLETED"}
        if part == "A1":
            report.update(verdict="INCONCLUSIVE", termination_reason="INFRA_ERROR")
        (directory / (task + ".report.json")).write_text(json.dumps(report))
    assert build_capability_profile([tmp_path])["overall"]["total"] == 0
    outcomes, _, _ = load_cohort_from_dirs({"m": [tmp_path]}, snapshot_path=export.DELTA)
    assert task not in outcomes["m"]
    archived, _, _ = load_cohort_from_dirs(
        {"m": [tmp_path]}, snapshot_path=export.DELTA, preserve_legacy_denominator=True,
    )
    assert archived["m"][task] is False


def test_public_v3_card_matches_the_frozen_rosters_and_pairwise_statistics(export):
    data = json.loads((ROOT / "web/src/data/v3Results.json").read_text())
    current, delta = load_snapshot(export.CURRENT), load_snapshot(export.DELTA)
    retained = {k: t for k, t in export.task_tracks(current).items() if k not in data["tasks"]}
    assert data["snapshot"] == current.snapshot_version and data["snapshotSha256"] == current.snapshot_sha256
    assert data["deltaSha256"] == delta.snapshot_sha256 and data["entries"] == len(delta.entries) == 17
    assert data["tasks"] == export.task_tracks(delta)
    assert Counter(data["tasks"].values()) == {"A": 5, "B": 2, "C": 5}
    assert len(retained) == data["calibration"]["retained"] == 36
    assert data["calibration"]["missing"] == 4 and sum(data["calibration"]["changed"].values()) == 14
    assert data["calibration"]["changed"].keys() <= retained.keys()
    rows = data["models"]
    assert len({row["id"] for row in rows}) == len(rows) >= 2
    for row in rows:
        assert row.keys() == {
            "id", "model", "effort", "harness", "version", "officialEligible", "passed", "byTrack",
            "outcomes", "measured", "seconds", "tokenItems", "tokens", "carry", "unavailable", "toolPolicy",
        }
        assert row["id"] == row["model"] + "@" + row["effort"]
        assert row["outcomes"].keys() == data["tasks"].keys()
        stops = {(x["task"], x["part"]) for x in row["unavailable"]}
        assert len(stops) == len(row["unavailable"])
        assert all(x["reason"] == "provider_safety" for x in row["unavailable"])
        assert stops == {
            (tid, f"A{i + 1}") for tid, code in row["outcomes"].items() for i, value in enumerate(code)
            if value == "?"
        }
        passed = Counter()
        for task, result in row["outcomes"].items():
            track = data["tasks"][task]
            assert len(result) == {"A": 2, "B": 1, "C": 3}[track]
            assert set(result) <= set(export.SYMBOL.values())
            passed[track] += int(set(result) == {"P"})
        assert row["byTrack"] == passed and sum(passed.values()) == row["passed"]
        for signal, total in (("A2", 5), ("B", 2), ("A1Repro", 5), ("A1Scenarios", 46)):
            m = row["measured"][signal]
            assert 0 <= m["passed"] <= m["observed"] <= total
        assert 0 <= row["tokenItems"] <= 17 and row["tokens"] >= 0 and row["seconds"] > 0
        if policy := row["toolPolicy"]:
            assert row["harness"] == "dsh-headless" and not row["officialEligible"]
            assert policy["initialItems"] + policy["restrictedItems"] == 17
            assert policy["linkedSessions"].keys() <= data["tasks"].keys()
            assert all(type(n) is int and n > 1 for n in policy["linkedSessions"].values())
        if carry := row["carry"]:
            missing, solved = map(set, (carry["missing"], carry["solved"]))
            assert not (missing & solved) and missing | solved <= retained.keys()
            assert len(solved) == carry["passed"] and carry["observed"] == 36 - len(missing)
            assert Counter(retained[tid] for tid in solved) == Counter(carry["byTrack"])
    assert data["statistics"] == export.cohort_statistics(rows, current, delta)
