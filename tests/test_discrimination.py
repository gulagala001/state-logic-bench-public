"""Single-trial common-item diagnosis, not a leaderboard."""
import json
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/audit_discrimination.py"


@pytest.fixture
def audit(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import audit_discrimination
    return audit_discrimination.audit


@pytest.fixture
def panel():
    return {
        "tasks": {"a": "A", "b": "B", "c": "C", "also": "C"},
        "models": [
            {"id": "one", "outcomes": {"a": "IP", "b": "P", "c": "PFF", "also": "PP?"}},
            {"id": "two", "outcomes": {"a": "PF", "b": "F", "c": "PPP", "also": "PIP"}},
            {"id": "three", "outcomes": {"a": "FF", "b": "P", "c": "FPP", "also": "PPP"}},
        ],
    }


def test_bundled_scorecard_reproduces_published_common_pair_statistics():
    result = subprocess.run([sys.executable, SCRIPT], capture_output=True, text=True, check=True, timeout=15)
    report = json.loads(result.stdout)
    published = json.loads((ROOT / "web/src/data/v3Results.json").read_text())["statistics"]["common"]
    assert sorted(published["tasks"]) == report["common"]
    assert len(report["all_pass"]) == 5
    assert report["all_nonpass"] == ["a30_oss_zod_union_shared_issue_coalesce"]
    assert report["different"] == [
        "a30_oss_redis_async_cluster_smigrated_reset", "b30_py_async_agent_tool_approval_loop",
        "c30_rs_serde_fenced_job_scheduler_daemon",
    ]
    assert report["identical_joint_models"] == [["gpt-6.2-astra@xhigh", "gpt-6.3-astra@xhigh"]]
    assert report["identical_joint_tasks"] == [report["all_pass"]]
    assert report["common_components"]["A"]["observed"] == 10
    assert report["all_observed_components"]["A"]["observed"] == 18
    assert report["common_components"]["C"]["functional_pass"] == 25
    assert report["common_components"]["C"]["joint_pass"] == 24
    pairs = {frozenset([p["model_a"], p["model_b"]]): p for p in report["pairs"]}
    assert len(pairs) == len(published["pairs"]) == 10
    for ref in published["pairs"]:
        actual = pairs[frozenset([ref["model_a"], ref["model_b"]])]
        assert actual["p_value"] == ref["p_value"]
        direction = 1 if actual["model_a"] == ref["model_a"] else -1
        assert actual["diff_pct"] == direction * ref["diff_pct"]
        assert actual["wins_a"] == len(actual["only_a"])
        assert actual["wins_b"] == len(actual["only_b"])
    assert sum(p["discordant"] for p in pairs.values()) == 16
    assert {k: v["discordant_pair_tasks"] for k, v in report["by_track"].items()} == {"A": 6, "B": 6, "C": 4}
    assert report["by_track"]["C"] == {
        "common": 5, "passed": 24, "observed": 25, "all_pass": 4, "all_nonpass": 0,
        "different": 1, "discordant_pair_tasks": 4, "pair_tasks": 50,
    }
    assert report["by_track"]["B"]["passed"] == 8
    assert report["by_track"]["B"]["observed"] == 10


def test_two_configs_show_splits_not_spurious_perfect_correlations(audit, panel):
    panel["models"] = panel["models"][:2]
    report = audit(panel)
    assert report["by_track"]["C"] == {
        "common": 1, "passed": 1, "observed": 2, "all_pass": 0, "all_nonpass": 0,
        "different": 1, "discordant_pair_tasks": 1, "pair_tasks": 1,
    }
    assert report["items"]["b"]["r_ir"] is None
    assert report["items"]["c"]["r_ir"] is None


def test_invalid_vs_missing_components_and_joint_equivalence(audit, panel):
    report = audit(panel)
    assert report["common"] == ["a", "b", "c"]
    assert report["excluded"] == {"also": {"one": "PP?"}}
    assert report["all_nonpass"] == ["a"]
    assert report["identical_joint_models"] == [["one", "three"]]
    assert report["items"]["a"]["r_ir"] is None
    assert report["common_components"]["A"] == {
        "observed": 3, "codes": {"IP": 1, "PF": 1, "FF": 1},
        "both": 0, "only_a1": 1, "only_a2": 1, "neither": 1,
    }
    assert report["common_components"]["C"]["lost_after_functional"] == [
        {"model": "one", "task": "c", "code": "PFF",
         "nonpassing_profiles": ["concurrent", "crash_recovery"]},
    ]
    observed = report["all_observed_components"]["C"]
    assert observed["observed"] == 5 and len(observed["lost_after_functional"]) == 2
    assert all(p["n_tasks"] == 3 for p in report["pairs"])
    assert not {"rank", "ranking", "leaderboard"} & report.keys()
    panel["models"].reverse()
    assert report == audit(panel)


def test_no_pair_specific_cherry_picking(audit, panel):
    # Two models share all four tasks, but may not use that larger denominator.
    panel["models"][0]["outcomes"].update(a="?F", b="?")
    report = audit(panel)
    assert report["common"] == ["c"]
    assert all(p["n_tasks"] == 1 for p in report["pairs"])
    assert report["items"]["c"]["r_ir"] is None
    panel["models"][0]["outcomes"]["c"] = "P?I"
    with pytest.raises(ValueError, match="No jointly observed"):
        audit(panel)


@pytest.mark.parametrize("change", [
    {"id": "one"}, {"id": " "}, {"id": None}, {"outcomes": None}, {"outcomes": {"a": "PP"}},
    {"byTrack": {"A": 0, "B": 0, "C": 2}}, {"passed": True}, {"passed": 2},
    {"unavailable": [{"task": "b", "part": "B", "reason": "stop"}]},
])
def test_bad_model_rows_are_not_silently_dropped(audit, panel, change):
    panel["models"][1].update(change)
    with pytest.raises(ValueError):
        audit(panel)


@pytest.mark.parametrize("task,code", [
    ("a", "P"), ("b", "PP"), ("c", "FF"), ("also", "PPX"), ("extra", "F"),
    ("a", None), ("a", ["P", "?"]), ("c", "P P"), ("c", "ppp"), ("b", 1),
])
def test_codes_require_exact_alphabet_and_arity(audit, panel, task, code):
    panel["models"][0]["outcomes"][task] = code
    with pytest.raises(ValueError):
        audit(panel)


@pytest.mark.parametrize("invalid", [{"tasks": {}}, {"tasks": {"bad": "A1"}}, {"entries": 4}, {"models": []}])
def test_invalid_roster(audit, panel, invalid):
    with pytest.raises(ValueError):
        audit(panel | invalid)


def test_absence_notes_must_match_encoded_component_once(audit, panel):
    row = panel["models"][0]
    row["unavailable"] = []
    with pytest.raises(ValueError, match="missing unavailable"):
        audit(panel)
    row["unavailable"].append({"task": "also", "part": "crash_recovery", "reason": "stopped"})
    assert audit(panel)["excluded"] == {"also": {"one": "PP?"}}
    row["unavailable"] *= 2
    with pytest.raises(ValueError, match="duplicate"):
        audit(panel)


def test_duplicate_json_keys_rejected_at_cli(tmp_path):
    candidate = tmp_path / "bad.json"
    candidate.write_text('{"tasks":{"x":"C","x":"B"},"models":[]}')
    result = subprocess.run([sys.executable, SCRIPT, candidate], capture_output=True, text=True, timeout=15)
    assert result.returncode == 2 and "Duplicate JSON key" in result.stderr
    assert not result.stdout


@pytest.fixture(scope="module")
def editor_runs(tmp_path_factory):
    """Run two known programs end to end through the CLI runner, without a model."""
    from slb.runner import ContestantSpec, SuiteRunConfig, run_benchmark_suite
    from slb.snapshot import SnapshotEntry, build_snapshot, compute_task_content_sha256

    root = tmp_path_factory.mktemp("workspace_reviews")
    task = ROOT / "examples/tasks_v3_1/c31_py_workspace_change_review"
    meta = json.loads((task / "task.json").read_text())
    entry = SnapshotEntry(content_sha256=compute_task_content_sha256(task), **{
        k: meta[k] for k in ("task_id", "track", "family", "tier", "quadrant", "origin_date")
    })
    snapshot = build_snapshot(snapshot_version="audit-fixture", entries=[entry])
    manifest = root / "snapshot.json"
    manifest.write_text(json.dumps(snapshot.public_view()))
    for name in ("reference_a", "reference_b"):
        contestant = ContestantSpec(
            command_template=(sys.executable, "-c", "import shutil,sys; print(sys.argv[2]); shutil.copytree(*sys.argv[1:])",
                              str(task / name), "{output_path}"),
            model=name, harness="trusted-fixture",
        )
        for out in (root / name, root / f"fresh-{name}" / "one"):
            run_benchmark_suite(contestant, SuiteRunConfig(
                tasks_dir=task.parent, out_dir=out, tracks=("C",), track_c_joint=True,
                snapshot_path=manifest,
            ))
    return root


def _run_cli(root, *args):
    return subprocess.run([
        sys.executable, SCRIPT, "--snapshot", root / "snapshot.json",
        "--run", f"red={root / 'reference_a'}", "--run", f"blue={root / 'reference_b'}", *args,
    ], capture_output=True, text=True, timeout=15)


def test_pure_c_runner_inputs_are_aggregated_without_copying_private_fields(editor_runs):
    result = _run_cli(editor_runs)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["all_pass"] == ["c31_py_workspace_change_review"]
    assert report["identical_joint_models"] == [["blue", "red"]]
    assert report["common_components"]["C"]["joint_pass"] == 2
    for raw in (str(editor_runs), "reference_a", "runner_meta", "candidate_path"):
        assert raw not in result.stdout
    assert _run_cli(editor_runs, "scorecard.json").returncode == 2


@pytest.fixture
def runner_copy(editor_runs, tmp_path):
    import shutil
    return shutil.copytree(editor_runs, tmp_path / "audit")


def test_runner_mixed_tracks_and_interruption_are_not_recast_as_failures(runner_copy):
    from slb.snapshot import SnapshotEntry, build_snapshot, load_snapshot

    manifest = runner_copy / "snapshot.json"
    entries = list(load_snapshot(manifest).entries)
    added = [SnapshotEntry(task_id=tr[0], track=tr, family="fixture", tier=3,
                           quadrant="system_tools_lang", origin_date="2026-12-12",
                           verification_mode="v2_design_kernel" if tr == "B" else None,
                           content_sha256="c" * 64) for tr in ("A1", "A2", "B")]
    snapshot = build_snapshot(snapshot_version="mixed", entries=entries + added)
    manifest.write_text(json.dumps(snapshot.public_view()))
    for run in runner_copy.glob("reference_*"):
        path = run / "summary.json"
        summary = json.loads(path.read_text())
        summary.update(snapshot_sha256=snapshot.snapshot_sha256, snapshot_version="mixed", total_reports=6)
        path.write_text(json.dumps(summary))
        first = next((run / "reports/C_functional").glob("*.json"))
        for entry in added:
            meta = json.loads(first.read_text())["runner_meta"]
            stopped = entry.track == "A1" and run.name == "reference_a"
            if stopped:
                meta["contestant_outcome"] = "NONZERO"
            if entry.track == "A1":
                meta["sandbox_isolation_mode"] = "in_process_formal"
            rep = dict(task_id=entry.task_id, track=entry.track, family=entry.family,
                       origin_date=entry.origin_date, tier=entry.tier, quadrant=entry.quadrant,
                       task_format="v2_design_kernel" if entry.track == "B" else "v2_paired_a",
                       content_sha256=entry.content_sha256, runner_meta=meta, coverage=[], score=0, official_eligible=False,
                       verdict="INCONCLUSIVE" if stopped else "INVALID",
                       termination_reason="INFRA_ERROR" if stopped else "COMPLETED")
            out = run / "reports" / entry.track / f"{entry.task_id}.report.json"
            out.parent.mkdir()
            out.write_text(json.dumps(rep))
    result = _run_cli(runner_copy)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["excluded"] == {"A": {"red": "?I"}}
    assert report["all_nonpass"] == ["B"]
    assert report["common_components"]["A"]["observed"] == 0
    assert report["all_observed_components"]["A"]["codes"] == {"II": 1}


@pytest.mark.parametrize("damage", [
    "missing", "duplicate", "content_sha256", "submission_sha256", "all_unbound",
    "verifier_revision", "fingerprint", "config", "snapshot", "settings", "isolation",
])
def test_runner_cannot_pool_unverified_evidence(runner_copy, damage):
    run = runner_copy / "reference_b"
    path = next((run / "reports/C_concurrent").glob("*.json"))
    report = json.loads(path.read_text())
    summary_path = run / "summary.json"
    summary = json.loads(summary_path.read_text())
    if damage == "missing":
        path.unlink()
        summary["total_reports"] -= 1
    elif damage == "duplicate":
        (path.parent / "copy.json").write_text(path.read_text())
        summary["total_reports"] += 1
    elif damage == "all_unbound":
        for path in (run / "reports").rglob("*.json"):
            copy = json.loads(path.read_text())
            del copy["submission_sha256"]
            path.write_text(json.dumps(copy))
    else:
        if damage in ("submission_sha256", "content_sha256"):
            report[damage] = "0" * 64
        elif damage == "verifier_revision":
            report[damage] += 1
        elif damage == "snapshot":
            summary["snapshot_sha256"] = "0" * 64
        elif damage == "settings":
            summary["runner_stats"]["contestant_timeout_seconds"] = 999
        elif damage == "fingerprint":
            report["runner_meta"]["contestant_fingerprint"] = "0" * 64
        elif damage == "isolation":
            report["runner_meta"]["sandbox_isolation_mode"] = "other"
        else:
            report["runner_meta"]["contestant_harness"] = "private-test-label"
        path.write_text(json.dumps(report))
    summary_path.write_text(json.dumps(summary))
    result = _run_cli(runner_copy)
    assert result.returncode == 2 and "invalid runner evidence" in result.stderr
    assert "private-test-label" not in result.stderr and str(runner_copy) not in result.stderr
    assert not result.stdout


def test_repeated_results_count_tasks_not_attempts(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from audit_discrimination import replication

    def pair(left, right):
        return [{"id": "alpha", "outcomes": left}, {"id": "beta", "outcomes": right}]

    data = {"tasks": {"design": "B", "delivery": "C", "repo": "A", "gap": "B"}, "rounds": [
        pair({"design": "P", "delivery": "PPP", "repo": "PP", "gap": "P"},
             {"design": "F", "delivery": "PPF", "repo": "PI", "gap": "F"}),
        pair({"design": "P", "delivery": "FPP", "repo": "PP", "gap": "P"},
             {"design": "F", "delivery": "PPP", "repo": "PF", "gap": "?"}),
    ]}
    report = replication(data)
    assert report["excluded"] == ["gap"]
    assert report["changed_tasks"] == {"alpha": ["delivery"], "beta": ["delivery"]}
    assert report["by_round"] == {"alpha": [3, 2], "beta": [0, 1]}
    assert report["pairs"] == [{
        "model_a": "alpha", "model_b": "beta", "always_only_a": ["design", "repo"],
        "always_only_b": [], "reversals": ["delivery"], "more_passes_a": 2,
        "more_passes_b": 0, "ties": 1, "sign_test_p": 0.5,
    }]
    data["rounds"][1][0]["id"] = "other"
    with pytest.raises(ValueError, match="same configuration"):
        replication(data)


def test_repeated_runs_require_separate_generations_and_matching_policy(runner_copy):
    import shutil

    args = ["--repeated"]
    for label, name in [("red", "reference_a"), ("blue", "reference_b")]:
        shards = runner_copy / f"again-{name}"
        shutil.copytree(runner_copy / name, shards / "one")
        args.extend(["--run", f"{label}={shards}"])
    # Neither a duplicated archive nor a missing second generation is a repeat.
    for extra in (args, args[:-2]):
        assert _run_cli(runner_copy, *extra).returncode == 2
    args = [arg.replace("again-reference_", "fresh-reference_") for arg in args]
    result = _run_cli(runner_copy, *args)
    assert result.returncode == 0, result.stderr
    assert str(runner_copy) not in result.stdout
    assert json.loads(result.stdout)["by_round"] == {"red": [1, 1], "blue": [1, 1]}
    root = runner_copy / "fresh-reference_a/one"
    summary_path = root / "summary.json"
    original = summary_path.read_bytes()
    for change in ["cache", "revision", "config"]:
        path = next((root / "reports/C_functional").glob("*.json"))
        unchanged = path.read_bytes()
        report = json.loads(unchanged)
        if change == "cache":
            report["runner_meta"]["cached"] = True
        elif change == "revision":
            report["verifier_revision"] += 1
        else:
            summary = json.loads(original)
            summary["contestant"]["config"] = {"effort": "different"}
            summary_path.write_text(json.dumps(summary))
        path.write_text(json.dumps(report))
        assert _run_cli(runner_copy, *args).returncode == 2
        path.write_bytes(unchanged)
        summary_path.write_bytes(original)


def test_published_contrasts_are_rebuilt_and_correct_for_multiplicity():
    result = subprocess.run([sys.executable, SCRIPT, "--release"], capture_output=True, text=True,
                            check=True, timeout=20)
    data = json.loads(result.stdout)
    stored = json.loads((ROOT / "web/src/data/v3Results.json").read_text())["statistics"]
    for name in ("common", "overlap"):
        view = data[name]
        assert view["tasks"] == stored[name]["tasks"]
        pairs = {frozenset([p["model_a"], p["model_b"]]): p for p in view["pairs"]}
        for row in stored[name]["pairs"]:
            observed = pairs[frozenset([row["model_a"], row["model_b"]])]
            assert round(observed["p_exact"], 6) == row["p_value"]
    assert len(data["common"]["different"]) == 3
    assert all(p["p_holm"] == 1 for p in data["common"]["pairs"])
    overlap = data["overlap"]
    assert len(overlap["different"]) == 29
    # Hand-calculated from the exclusive wins for the six pairs. The two
    # smallest raw p-values must be tied after the running-maximum step.
    assert sorted(p["p_holm"] for p in overlap["pairs"]) == pytest.approx([
        0.0003962516784667969, 0.0003962516784667969, 0.01030731201171875,
        0.022613525390625, 0.359375, 0.7744140625,
    ])
    for track, subset in overlap["without_track"].items():
        assert subset["passed"].keys() == overlap["passed"].keys()
        assert subset["tasks"] == [t for t in overlap["tasks"] if t[0].upper() != track]
