"""Unit tests for slb.profile (5-dimension capability profiler) and Track A1 multi-language identifier matching."""

from __future__ import annotations

import json
from pathlib import Path

from slb.cli import main as cli_main
from slb.profile import build_capability_profile
from slb.v2.track_a_paired import _identifier_matches_alias, _normalize_identifier


def test_a1_multilang_identifier_normalization_and_segment_matching() -> None:
    # Rust crate prefix + lifetime generic + prose explanation
    sub_rs = _normalize_identifier("tokio/src/util/wake.rs::WakerRef<'a> - borrow-lifetime wrapper")
    alias_rs = _normalize_identifier("util::wake::WakerRef")
    assert _identifier_matches_alias(sub_rs, alias_rs)
    assert _identifier_matches_alias(_normalize_identifier("tokio::util::wake::WakerRef"), alias_rs)

    # Go file prefix + parenthetical type annotation
    sub_go = _normalize_identifier("server/consumer.go: consumer.pendingDeliveries (map[uint64]*jsPubMsg)")
    alias_go = _normalize_identifier("consumer.pendingDeliveries")
    assert _identifier_matches_alias(sub_go, alias_go)

    # Strict segment boundary: arbitrary substrings must NEVER match
    assert not _identifier_matches_alias(_normalize_identifier("notpendingDeliveries"), _normalize_identifier("pendingDeliveries"))
    assert not _identifier_matches_alias(_normalize_identifier("pendingDeliveriesExtra"), _normalize_identifier("pendingDeliveries"))


def test_capability_profile_computes_five_axes_and_decoupled_slices(tmp_path: Path) -> None:
    rep = tmp_path / "reports"
    for sub in ("B", "A1", "A2", "C_functional", "C_concurrent", "C_crash_recovery"):
        (rep / sub).mkdir(parents=True)

    # Track B: 1 PASS, 1 false-safety FAIL (gate1 pass, gate2 fail)
    (rep / "B" / "b23_go_one.json").write_text(json.dumps({
        "task_id": "b23_go_one", "track": "B", "quadrant": "distributed_physical_control",
        "origin_date": "2026-11-27", "verdict": "PASS",
        "stats": {"gates": {
            "gate1_safety": {"passed": True}, "gate2_usability": {"passed": True},
            "gate3_self_healing": {"passed": True}, "gate4_fuzz_interleaving": {"passed": True},
        }},
        "runner_meta": {"contestant_wall_seconds": 100.0, "token_usage": {"total_tokens": 20000}},
    }))
    (rep / "B" / "b23_ts_two.json").write_text(json.dumps({
        "task_id": "b23_ts_two", "track": "B", "quadrant": "client_interaction",
        "origin_date": "2026-11-27", "verdict": "FAIL", "error_kind": "GATE_FAILED",
        "stats": {"gates": {
            "gate1_safety": {"passed": True}, "gate2_usability": {"passed": False},
            "gate3_self_healing": {"passed": False}, "gate4_fuzz_interleaving": {"passed": False},
        }},
        "runner_meta": {"contestant_wall_seconds": 200.0, "token_usage": {"total_tokens": 40000}},
    }))

    # Track C: 1 full PASS, 1 happy-path PASS -> crash FAIL
    for tid, conc_v, crash_v in (("c23_rs_one", "PASS", "PASS"), ("c23_go_two", "PASS", "FAIL")):
        for prof, v in (("functional", "PASS"), ("concurrent", conc_v), ("crash_recovery", crash_v)):
            (rep / f"C_{prof}" / f"{tid}.json").write_text(json.dumps({
                "task_id": tid, "track": "C", "program_profile": prof, "quadrant": "system_tools_lang",
                "origin_date": "2026-11-27", "verdict": v,
                "runner_meta": {"contestant_wall_seconds": 120.0, "token_usage": {"total_tokens": 30000}},
            }))

    # Track A: 1 grounded (PP), 1 lucky-patch (FP), 1 P2P regression (FF)
    for tid, v1, v2, ek2 in (
        ("a23_oss_zod_one", "PASS", "PASS", None),
        ("a23_oss_tokio_two", "FAIL", "PASS", None),
        ("a23_oss_nats_three", "FAIL", "FAIL", "A2_P2P_FAIL"),
    ):
        (rep / "A1" / f"{tid}.json").write_text(json.dumps({
            "task_id": tid, "track": "A1", "quadrant": "system_tools_lang", "origin_date": "2026-11-27",
            "verdict": v1, "runner_meta": {"contestant_wall_seconds": 50.0, "token_usage": {"total_tokens": 10000}},
        }))
        (rep / "A2" / f"{tid}.json").write_text(json.dumps({
            "task_id": tid, "track": "A2", "quadrant": "system_tools_lang", "origin_date": "2026-11-27",
            "verdict": v2, "error_kind": ek2,
            "runner_meta": {"contestant_wall_seconds": 80.0, "token_usage": {"total_tokens": 15000}},
        }))

    out_file = tmp_path / "profile.json"
    rc = cli_main(["profile", "--reports-dir", str(tmp_path), "--out", str(out_file)])
    assert rc == 0
    prof = json.loads(out_file.read_text())

    assert prof["overall"]["passed"] == 3
    assert prof["overall"]["total"] == 7
    cp = prof["capability_profile"]
    assert cp["architecture_design"]["false_safety_count"] == 1
    assert cp["code_understanding_debugging"]["grounded_repair"] == 1
    assert cp["code_understanding_debugging"]["lucky_patch"] == 1
    assert cp["code_understanding_debugging"]["blind_spot"] == 1
    assert cp["production_engineering"]["track_c_survival_pct"] == 50.0
    assert cp["code_reliability"]["p2p_regression_count"] == 1
    assert prof["honest_boundaries"]["k_trials"] == 1
    assert prof["honest_boundaries"]["pass_power_k"] is None
    assert set(prof["sub_leaderboards"]["by_language"].keys()) == {"go", "rust", "typescript"}


def test_reliability_observed_evidence_edge_cases_and_sync_parity(tmp_path: Path) -> None:
    """Lock recurring failure modes caught in the blinded ablation eval into permanent tests."""
    from slb.profile import observe_track_a2_p2p, observe_track_b_safety_gate

    # 1. Stale positive A2_P2P coverage on F2P/INFRA failure or impossible passed>total MUST be unobserved
    assert observe_track_a2_p2p({"verdict": "FAIL", "error_kind": "A2_F2P_FAIL", "coverage": ["A2_P2P(1/1)"]}) is None
    assert observe_track_a2_p2p({"verdict": "FAIL", "error_kind": "INFRA_ERROR", "coverage": ["A2_P2P(2/2)"]}) is None
    assert observe_track_a2_p2p({"verdict": "PASS", "coverage": ["A2_P2P(3/2)"]}) is None
    assert observe_track_a2_p2p({"verdict": "FAIL", "error_kind": "A2_P2P_FAIL"}) is False

    # 2. Boolean checks_run and checks_run=0 MUST be rejected as unobserved
    assert observe_track_b_safety_gate({"stats": {"gates": {"gate1_safety": {"passed": True, "checks_run": True}}}}) is None
    assert observe_track_b_safety_gate({"stats": {"gates": {"gate1_safety": {"passed": False, "checks_run": 0}}}}) is None
    assert observe_track_b_safety_gate({"stats": {"gates": {"gate1_safety": {"passed": True, "checks_run": 2}}}}) is True

    # 3. Standalone A2 report (without A1) is counted identically in profile.py and observe_track_a2_p2p
    rep = tmp_path / "reports"
    (rep / "A2").mkdir(parents=True)
    (rep / "A2" / "a23_standalone.json").write_text(json.dumps({
        "task_id": "a23_standalone", "track": "A2", "verdict": "PASS",
        "origin_date": "2026-11-27", "coverage": ["A2_F2P(1/1)", "A2_P2P(4/4)"],
    }))
    prof = build_capability_profile([tmp_path])
    cr = prof["capability_profile"]["code_reliability"]
    assert cr["p2p_suites_passed"] == 1 and cr["p2p_suites_total"] == 1 and cr["p2p_unobserved_count"] == 0
