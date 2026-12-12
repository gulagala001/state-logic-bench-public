"""Unit, CLI, and Hypothesis property tests for slb.stats (invariants #14-#18 + exact convolution)."""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from slb.cli import main as cli_main
from slb.scoring import summarize_reports
from slb.snapshot import SnapshotEntry, build_snapshot
from slb.stats import (
    audit_cohort,
    exact_mcnemar,
    fit_rasch_1pl,
    format_cohort_audit_markdown,
    kr20_reliability,
    load_cohort_from_dirs,
    paired_bootstrap_diff_ci,
    pearson_corr,
    wilson_ci95,
)


def test_wilson_ci95_matches_known_values_and_small_proportions() -> None:
    assert wilson_ci95(0, 0) is None
    ci = wilson_ci95(32, 48)
    assert ci is not None
    assert ci["low_pct"] == pytest.approx(52.54, abs=0.05)
    assert ci["high_pct"] == pytest.approx(78.32, abs=0.05)
    assert ci["half_width_pct"] == pytest.approx(12.89, abs=0.05)

    # Invariant #16: small nonzero proportion retains strictly positive unrounded endpoints
    tiny = wilson_ci95(1, 120000)
    assert tiny is not None and 0.0 < tiny["low"] < 1 / 120000 < tiny["high"] and tiny["half_width"] > 0.0

    with pytest.raises(ValueError):
        wilson_ci95(True, 2)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        wilson_ci95(-1, 5)


@given(n=st.integers(min_value=1, max_value=500), k=st.integers(min_value=0, max_value=500))
@settings(max_examples=80)
def test_wilson_ci95_property_bounds_and_monotonicity(n: int, k: int) -> None:
    k = min(k, n)
    ci = wilson_ci95(k, n)
    assert ci is not None
    p = k / n
    assert 0.0 <= ci["low"] <= p <= ci["high"] <= 1.0
    assert ci["half_width"] > 0.0
    if k < n:
        ci_next = wilson_ci95(k + 1, n)
        assert ci_next is not None
        assert ci_next["low"] > ci["low"]
        assert ci_next["high"] > ci["high"]


def test_exact_mcnemar_boundary_rational_consistency_and_odd_symmetry() -> None:
    # Invariant #15 witness 1: (7936, 7690) exact p < 0.05 despite rounding to 0.050000
    va = [1] * 7936 + [0] * 7690
    vb = [0] * 7936 + [1] * 7690
    mc = exact_mcnemar(va, vb)
    assert mc["significant_05"] is True
    assert mc["p_value_exact"] < 0.05

    # Invariant #15 witness 2: odd central pair (501, 502) has exact p == 1.0
    mc_odd = exact_mcnemar([1] * 501 + [0] * 502, [0] * 501 + [1] * 502)
    assert mc_odd["p_value_exact"] == 1.0
    assert mc_odd["p_value"] == 1.0
    assert mc_odd["significant_05"] is False

    # Invariant #15 witness 3: audit_cohort pairwise and cliques MUST agree at boundary
    small_va = [1] * 10 + [0] * 2 + [1] * 5 + [0] * 5
    small_vb = [0] * 10 + [1] * 2 + [1] * 5 + [0] * 5
    tasks = {f"t{i}": {"track": "B"} for i in range(len(small_va))}
    audit = audit_cohort(
        {"A": {f"t{i}": bool(small_va[i]) for i in range(len(small_va))}, "B": {f"t{i}": bool(small_vb[i]) for i in range(len(small_vb))}},
        tasks,
    )
    assert audit["pairwise"][0]["significant_05"] is True
    assert audit["significance_cliques"][0]["ties_below"] == []
    assert audit["significance_cliques"][0]["first_significant_below"]["model"] == "B"


@given(wins_a=st.integers(min_value=0, max_value=40), wins_b=st.integers(min_value=0, max_value=40))
@settings(max_examples=80)
def test_exact_mcnemar_matches_fraction_oracle(wins_a: int, wins_b: int) -> None:
    va = [1] * wins_a + [0] * wins_b + [1, 0]
    vb = [0] * wins_a + [1] * wins_b + [1, 0]
    mc = exact_mcnemar(va, vb)
    n = wins_a + wins_b
    if n == 0:
        expected = Fraction(1, 1)
    else:
        import math
        k = min(wins_a, wins_b)
        tail = sum(math.comb(n, i) for i in range(k + 1))
        expected = min(Fraction(1, 1), Fraction(2 * tail, 1 << n))
    assert mc["significant_05"] is (expected < Fraction(1, 20))
    assert mc["significant_01"] is (expected < Fraction(1, 100))
    assert mc["p_value_exact"] == pytest.approx(float(expected), abs=1e-12)


@given(
    pairs=st.lists(st.tuples(st.booleans(), st.booleans()), min_size=1, max_size=60),
)
@settings(max_examples=80)
def test_paired_bootstrap_exact_convolution_properties(pairs: list[tuple[bool, bool]]) -> None:
    va = [a for a, _ in pairs]
    vb = [b for _, b in pairs]
    res = paired_bootstrap_diff_ci(va, vb, exact=True)
    rev = paired_bootstrap_diff_ci(vb, va, exact=True)
    assert -100.0 <= res["ci_low_pct"] <= res["diff_pct"] <= res["ci_high_pct"] <= 100.0
    assert res["diff_pct"] == pytest.approx(-rev["diff_pct"], abs=0.02)
    assert res["ci_low_pct"] == pytest.approx(-rev["ci_high_pct"], abs=0.02)
    assert res["ci_high_pct"] == pytest.approx(-rev["ci_low_pct"], abs=0.02)


@given(k=st.integers(min_value=0, max_value=300))
@settings(max_examples=40)
def test_pearson_corr_overflow_safe_scale_invariance(k: int) -> None:
    val = float(2**k)
    assert pearson_corr([0.0, val], [0.0, val]) == 1.0
    assert pearson_corr([0.0, val], [val, 0.0]) == -1.0


def test_strict_binary_ragged_and_incomplete_c_loader_rejection(tmp_path: Path) -> None:
    # Invariant #14: reject nonbinary values, ragged matrices, zero n_boot
    with pytest.raises(ValueError):
        exact_mcnemar(["FAIL"], [False])
    with pytest.raises(ValueError):
        kr20_reliability([[0, 0], [0, 0, 1]])
    with pytest.raises(ValueError):
        paired_bootstrap_diff_ci([1, 0], [0, 1], n_boot=0)

    # Incomplete Track C (missing concurrent/crash) must be omitted, NOT silently coerced to False
    snap = build_snapshot(
        snapshot_version="v_c",
        created_date="2026-12-08",
        entries=[
            SnapshotEntry(
                task_id="c23_go_x", track="C", family="fx", origin_date="2026-11-27",
                tier=3, quadrant="system_tools_lang", content_sha256="a" * 64,
            )
        ],
    )
    snap_path = tmp_path / "snap.public.json"
    snap_path.write_text(json.dumps(snap.public_view()), encoding="utf-8")
    cf = tmp_path / "m1/reports/C_functional"
    cf.mkdir(parents=True)
    (cf / "c23_go_x.json").write_text(json.dumps({"task_id": "c23_go_x", "track": "C", "profile": "functional", "verdict": "PASS"}))
    outcomes, _, _ = load_cohort_from_dirs({"m1": [tmp_path / "m1"]}, snapshot_path=snap_path)
    assert "c23_go_x" not in outcomes["m1"]


@given(
    k=st.integers(min_value=4, max_value=80),
    base=st.lists(st.integers(min_value=0, max_value=1), min_size=4, max_size=80),
)
@settings(max_examples=40)
def test_rasch_1pl_strict_dominance_property(k: int, base: list[int]) -> None:
    row_weak = [base[i % len(base)] for i in range(k)]
    # Flip at least one 0 -> 1 so row_strong strictly dominates row_weak
    row_strong = list(row_weak)
    if 0 not in row_strong:
        row_weak[0] = 0
    else:
        idx = row_strong.index(0)
        row_strong[idx] = 1
    theta, b = fit_rasch_1pl([row_strong, row_weak])
    assert theta[0] > theta[1]
    assert abs(sum(b) / len(b)) < 1e-9


def test_rasch_1pl_k200_regression_and_cohort_audit_flags() -> None:
    # Invariant #18 exact witness (K=200 previously reversed!)
    th200, _ = fit_rasch_1pl([[1] * 101 + [0] * 99, [1] * 99 + [0] * 101])
    assert th200[0] > th200[1]

    outcomes = {
        "m_strong": {"t_floor": False, "t_ceil": True, "t_g1": True, "t_g2": True, "t_g3": True, "t_g4": True, "t_inv": False},
        "m_mid1":   {"t_floor": False, "t_ceil": True, "t_g1": True, "t_g2": True, "t_g3": False, "t_g4": True, "t_inv": False},
        "m_mid2":   {"t_floor": False, "t_ceil": True, "t_g1": True, "t_g2": False, "t_g3": False, "t_g4": False, "t_inv": True},
        "m_weak":   {"t_floor": False, "t_ceil": True, "t_g1": False, "t_g2": False, "t_g3": False, "t_g4": False, "t_inv": True},
    }
    meta = {
        "t_floor": {"track": "B", "language": "python", "quadrant": "client_interaction"},
        "t_ceil": {"track": "B", "language": "python", "quadrant": "client_interaction"},
        "t_g1": {"track": "B", "language": "go", "quadrant": "system_tools_lang"},
        "t_g2": {"track": "A", "language": "rust", "quadrant": "system_tools_lang"},
        "t_g3": {"track": "A", "language": "typescript", "quadrant": "business_collab_server"},
        "t_g4": {"track": "B", "language": "typescript", "quadrant": "client_interaction"},
        "t_inv": {"track": "C", "language": "rust", "quadrant": "distributed_physical_control"},
    }
    audit = audit_cohort(outcomes, meta, snapshot_version="v_test")
    assert audit["model_order"] == ["m_strong", "m_mid1", "m_mid2", "m_weak"]
    assert audit["bootstrap_method"] == "exact_convolution"
    assert audit["models"][0]["rasch_theta"] > audit["models"][-1]["rasch_theta"]
    by_id = {it["task_id"]: it for it in audit["items"]}
    assert "floor_0pct" in by_id["t_floor"]["flags"]
    assert "ceiling_100pct" in by_id["t_ceil"]["flags"]
    assert "negative_discrimination" in by_id["t_inv"]["flags"]
    assert by_id["t_inv"]["r_ir"] < 0
    assert by_id["t_g2"]["r_ir"] > 0.5
    assert by_id["t_floor"]["rasch_b"] > by_id["t_ceil"]["rasch_b"]

    k20 = kr20_reliability([[1, 1, 1], [1, 1, 0], [1, 0, 0], [0, 0, 0]])
    assert k20 is not None and k20 > 0.7

    md = format_cohort_audit_markdown(audit)
    assert "StateLogic-Bench Cohort Statistical & Psychometric Audit" in md


def test_scoring_summary_includes_wilson_ci95_and_cli_audit_stats(tmp_path: Path) -> None:
    reps = [
        {
            "task_id": "b_one", "track": "B", "family": "fam1", "origin_date": "2026-11-27",
            "tier": 2, "quadrant": "client_interaction", "verdict": "PASS",
            "coverage": ["EXHAUSTIVE"], "termination_reason": "COMPLETED", "official_eligible": True,
        },
        {
            "task_id": "b_two", "track": "B", "family": "fam2", "origin_date": "2026-11-27",
            "tier": 2, "quadrant": "client_interaction", "verdict": "FAIL",
            "coverage": ["EXHAUSTIVE"], "termination_reason": "COUNTEREXAMPLE_FOUND", "official_eligible": True,
        },
    ]
    summary = summarize_reports(reps)
    ci = summary["tracks"]["B"]["full_snapshot"]["micro_wilson_ci95"]
    assert ci is not None
    assert ci["low_pct"] < 50.0 < ci["high_pct"]

    snap = build_snapshot(
        snapshot_version="v_unit",
        created_date="2026-12-08",
        entries=[
            SnapshotEntry(
                task_id="b23_go_one", track="B", family="f1", origin_date="2026-11-27",
                tier=3, quadrant="system_tools_lang", content_sha256="a" * 64,
            ),
            SnapshotEntry(
                task_id="b23_ts_two", track="B", family="f2", origin_date="2026-11-27",
                tier=3, quadrant="client_interaction", content_sha256="b" * 64,
            ),
        ],
    )
    snap_path = tmp_path / "snap.public.json"
    snap_path.write_text(json.dumps(snap.public_view()), encoding="utf-8")
    for mname, verdicts in (("model_a", ("PASS", "PASS")), ("model_b", ("PASS", "FAIL"))):
        bdir = tmp_path / mname / "reports" / "B"
        bdir.mkdir(parents=True)
        for tid, v in zip(("b23_go_one", "b23_ts_two"), verdicts):
            (bdir / f"{tid}.json").write_text(json.dumps({"task_id": tid, "track": "B", "verdict": v}), encoding="utf-8")

    out_json = tmp_path / "audit.json"
    rc = cli_main([
        "audit-stats", "--snapshot", str(snap_path),
        "--model", f"model_a={tmp_path / 'model_a'}",
        "--model", f"model_b={tmp_path / 'model_b'}",
        "--out", str(out_json),
    ])
    assert rc == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["model_count"] == 2 and payload["task_count"] == 2
    assert payload["models"][0]["model"] == "model_a" and payload["models"][0]["passed"] == 2


def test_adversarial_numeric_and_verdict_edge_cases(tmp_path: Path) -> None:
    """Lock exact McNemar small-tail representation, exact Pearson centering, wilson(1,0), and missing verdicts."""
    mc = exact_mcnemar([1] * 1000, [0] * 1000)
    assert mc["p_value_exact"] == 2.0 ** -999
    assert mc["significant_05"] is True and mc["significant_01"] is True

    assert pearson_corr([1e308, 9e307], [1.0, 2.0]) == -1.0
    assert pearson_corr([2**300, 2**300 + 1], [0, 1]) == 1.0

    with pytest.raises(ValueError):
        wilson_ci95(1, 0)
    assert wilson_ci95(0, 0) is None

    # Track C report missing `verdict` must be omitted as unobserved, NOT coerced to False.
    snap = build_snapshot(
        snapshot_version="v_verdict",
        created_date="2026-12-08",
        entries=[
            SnapshotEntry(
                task_id="c23_go_x", track="C", family="fx", origin_date="2026-11-27",
                tier=3, quadrant="system_tools_lang", content_sha256="c" * 64,
            )
        ],
    )
    sp = tmp_path / "snap.public.json"
    sp.write_text(json.dumps(snap.public_view()), encoding="utf-8")
    for sub_d, body in (
        ("C_functional", {"task_id": "c23_go_x", "track": "C", "profile": "sequential", "http_profile": "functional", "verdict": "PASS"}),
        ("C_concurrent", {"task_id": "c23_go_x", "track": "C", "profile": "concurrent", "http_profile": "concurrent", "verdict": "PASS"}),
        ("C_crash_recovery", {"task_id": "c23_go_x", "track": "C", "profile": "crash_recovery", "http_profile": "crash_recovery"}),
    ):
        d = tmp_path / "m1/reports" / sub_d
        d.mkdir(parents=True)
        (d / "c23_go_x.json").write_text(json.dumps(body), encoding="utf-8")
    outcomes, _, _ = load_cohort_from_dirs({"m1": [tmp_path / "m1/reports"]}, snapshot_path=sp)
    assert "c23_go_x" not in outcomes["m1"]


def test_snapshot_analytics_reject_a_different_edition_even_if_overwritten(tmp_path: Path) -> None:
    from slb.profile import build_capability_profile

    task = "c31_go_relay"
    snapshot = build_snapshot(snapshot_version="new", entries=[
        SnapshotEntry(task_id=task, track="C", family="relay", origin_date="2026-12-12",
                      tier=3, quadrant="system_tools_lang", content_sha256="a" * 64),
    ])
    manifest = tmp_path / "public.json"
    manifest.write_text(json.dumps(snapshot.public_view()))
    early, current = tmp_path / "early", tmp_path / "current"
    early.mkdir()
    current.mkdir()
    for profile in ("functional", "concurrent", "crash_recovery"):
        row = dict(task_id=task, track="C", program_profile=profile, verdict="PASS",
                   content_sha256="a" * 64, submission_sha256="b" * 64)
        (current / f"{profile}.json").write_text(json.dumps(row))
        if profile == "concurrent":
            (early / "old.json").write_text(json.dumps(row | {"content_sha256": "c" * 64}))
    for inputs in ([early, current], [current, early]):
        with pytest.raises(ValueError, match="content_sha256 mismatches snapshot"):
            load_cohort_from_dirs({"model": inputs}, snapshot_path=manifest)
        with pytest.raises(ValueError, match="content_sha256 mismatches snapshot"):
            build_capability_profile(inputs, snapshot_path=manifest)
    outcomes, meta, _ = load_cohort_from_dirs({"model": [current]}, snapshot_path=manifest)
    assert outcomes == {"model": {task: True}}
    assert meta[task]["wave"] == "v3.1"
    assert build_capability_profile([current], snapshot_path=manifest)["overall"]["total"] == 1


def test_sync_active_results_dynamic_psychometrics(tmp_path: Path) -> None:
    """Verify scripts/sync_active_results.py computes dynamic cohort psychometrics via slb.stats."""
    import importlib.util
    import sys

    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    sys.path.insert(0, str(scripts_dir))
    try:
        spec = importlib.util.spec_from_file_location("sync_active_results", scripts_dir / "sync_active_results.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(scripts_dir))

    entries = [
        SnapshotEntry(
            task_id=f"b23_go_t{i:02d}", track="B", family=f"f{i}", origin_date="2026-11-27",
            tier=3, quadrant="system_tools_lang", content_sha256=f"{i:064x}",
        )
        for i in range(10)
    ]
    snap = build_snapshot(snapshot_version="v_sync_unit", created_date="2026-12-08", entries=entries)
    snap_path = tmp_path / "snap.public.json"
    snap_path.write_text(json.dumps(snap.public_view()), encoding="utf-8")

    # 3 models: leader 10/10, close runner-up 9/10 (tie), weak 1/10 (significant drop)
    patterns = {
        "leader@xhigh": [True] * 10,
        "runner@high": [True] * 9 + [False],
        "weak@max": [True] + [False] * 9,
    }
    run_dirs: dict[str, Path] = {}
    for key, vec in patterns.items():
        rdir = tmp_path / key.replace("@", "_")
        bdir = rdir / "reports" / "B"
        bdir.mkdir(parents=True)
        for i, ok in enumerate(vec):
            (bdir / f"b23_go_t{i:02d}.json").write_text(
                json.dumps({"task_id": f"b23_go_t{i:02d}", "track": "B", "verdict": "PASS" if ok else "FAIL"}),
                encoding="utf-8",
            )
        run_dirs[key] = rdir

    res = mod.build_cohort_psychometrics(tmp_path, snap_path, snap, run_dirs)
    assert res is not None
    assert res["models"] == 3 and res["tasks"] == 10
    assert res["leaderModel"] == "leader" and res["leaderEffort"] == "xhigh" and res["leaderPassed"] == 10
    assert res["topTieCount"] == 2 and res["tieBandMinPassed"] == 9
    assert res["firstSignificantBelowRank"] == 3 and res["firstSignificantModel"] == "weak"
    assert res["firstSignificantPassed"] == 1 and res["firstSignificantP"] < 0.05
    assert res["byModelEffort"]["leader@xhigh"]["vsLeaderP"] is None
    assert res["byModelEffort"]["runner@high"]["significantBelowLeader"] is False
    assert res["byModelEffort"]["weak@max"]["significantBelowLeader"] is True
    assert res["byModelEffort"]["weak@max"]["vsLeaderPair"] == [9, 0]
