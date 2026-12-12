"""Compute capability profiles and slices from observed verifier reports and telemetry."""

from __future__ import annotations

import json
import re
import statistics
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from slb.scoring import validate_track_c_submission
from slb.snapshot import load_snapshot
from slb.stats import _infer_language_fallback, wilson_ci95

_A2_P2P_COV_RE = re.compile(r"^A2_P2P\((\d+)/(\d+)\)$")


def observe_track_b_safety_gate(report: Mapping[str, Any]) -> Optional[bool]:
    """Return observed Gate 1 safety pass/fail for a Track B report, or None if unexecuted."""
    gates = (report.get("stats") or {}).get("gates")
    if not isinstance(gates, Mapping):
        return None
    gate1 = gates.get("gate1_safety")
    if not isinstance(gate1, Mapping):
        return None
    if "checks_run" in gate1:
        checks = gate1.get("checks_run")
        if isinstance(checks, bool) or not isinstance(checks, int) or checks <= 0:
            return None
        passed = gate1.get("passed")
        return passed if isinstance(passed, bool) else None
    passed = gate1.get("passed")
    return passed if isinstance(passed, bool) else None


def observe_track_a2_p2p(report: Mapping[str, Any]) -> Optional[bool]:
    """Return observed P2P suite pass/fail for a Track A2 report, or None if P2P did not execute."""
    ek = str(report.get("error_kind") or "")
    tr = str(report.get("termination_reason") or "")
    verdict = str(report.get("verdict") or "")
    if "P2P" in ek:
        return False
    # Reports stopped at F2P failure, infrastructure failure, or invalid/inconclusive execution
    # never establish a trustworthy P2P pass even if stale coverage tokens appear.
    if (
        "F2P" in ek
        or "INFRA" in ek
        or tr in ("INFRA_ERROR", "CHECKER_BUDGET_EXCEEDED")
        or verdict in ("INCONCLUSIVE", "INVALID")
    ):
        return None
    cov = report.get("coverage")
    if isinstance(cov, list):
        for token in cov:
            if not isinstance(token, str):
                continue
            m = _A2_P2P_COV_RE.fullmatch(token.strip())
            if m:
                passed, total = int(m.group(1)), int(m.group(2))
                if total <= 0 or passed > total:
                    return None
                return passed == total
        return None
    # Minimal legacy unit-test fixture without coverage key: PASS implies P2P passed.
    if verdict == "PASS":
        return True
    return None

_QUADRANT_CANON = {
    "client_interaction": "client_interaction",
    "business_collab_server": "business_collab_server",
    "system_tools_lang": "system_tools_lang",
    "distributed_physical_control": "distributed_physical_control",
    "network_protocol_io": "distributed_physical_control",
}


def _infer_language(task_id: str, report: Optional[Dict[str, Any]] = None) -> str:
    if report and isinstance(report.get("language"), str) and report["language"]:
        lang = report["language"].lower()
        return "typescript" if lang in ("js", "javascript", "ts", "typescript") else lang
    return _infer_language_fallback(task_id)


def _load_reports_from_dirs(
    report_dirs: Sequence[Path], *, preserve_legacy_denominator: bool = False,
    expected_roster: Optional[Mapping[Tuple[str, str], Mapping[str, Any]]] = None,
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    buckets: Dict[str, Dict[str, Dict[str, Any]]] = {
        "A1": {},
        "A2": {},
        "B": {},
        "C_functional": {},
        "C_concurrent": {},
        "C_crash_recovery": {},
    }
    for root in report_dirs:
        base = Path(root)
        rdir = base / "reports" if (base / "reports").is_dir() else base
        if not rdir.is_dir():
            continue
        for path in sorted(rdir.rglob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or not data.get("task_id"):
                continue
            tid = str(data["task_id"])
            track = str(data.get("track") or "")
            parent = path.parent.name
            if track == "A1" or parent == "A1":
                label = "A1"
            elif track == "A2" or parent == "A2":
                label = "A2"
            elif track == "B" or parent == "B":
                label = "B"
            elif track == "C" or parent.startswith("C"):
                prof = str(data.get("program_profile") or data.get("http_profile") or data.get("profile") or "")
                if parent == "C_concurrent" or prof == "concurrent":
                    label = "C_concurrent"
                elif parent == "C_crash_recovery" or prof == "crash_recovery":
                    label = "C_crash_recovery"
                else:
                    label = "C_functional"
            else:
                continue
            # Check each input before a later directory can overwrite it. Old
            # archives may lack a digest, but a known different edition is never usable.
            if expected_roster is not None:
                key = (label.split("_")[0], tid)
                if key not in expected_roster:
                    continue
                digest = data.get("content_sha256")
                if digest is not None and digest != expected_roster[key]["content_sha256"]:
                    raise ValueError(f"Report {key} content_sha256 mismatches snapshot; stale report rejected")
            buckets[label][tid] = data
    profiles = [bucket for label, bucket in buckets.items() if label.startswith("C_")]
    for tid in set().union(*profiles):
        validate_track_c_submission(tid, [bucket[tid] for bucket in profiles if tid in bucket])
    # A provider stop or exhausted checker supplies no binary observation.
    # Keep the underlying report in the run archive and in slb summarize.
    if not preserve_legacy_denominator:
        for bucket in buckets.values():
            for tid, report in list(bucket.items()):
                if (report.get("verdict") not in ("PASS", "FAIL", "INVALID")
                        or report.get("termination_reason") == "INFRA_ERROR"):
                    del bucket[tid]
    return buckets


def _pct(num: int, den: int) -> Optional[float]:
    return round(100.0 * num / den, 2) if den > 0 else None


def build_capability_profile(
    report_dirs: Sequence[Path],
    *,
    snapshot_path: Optional[Path] = None,
    knowledge_cutoff: str = "2026-10-01",
    include_retired: bool = False,
    preserve_legacy_denominator: bool = False,
) -> Dict[str, Any]:
    """Compute the 5-dimension engineering capability profile and independent slice boards."""
    roster = None
    meta_by_task: Dict[str, Dict[str, Any]] = {}
    snapshot_version: Optional[str] = None
    if snapshot_path is not None:
        snap = load_snapshot(Path(snapshot_path))
        snapshot_version = snap.snapshot_version
        roster = snap.expected_roster(include_retired=include_retired)
        for entry in snap.entries:
            if entry.is_private_anchor:
                continue
            meta_by_task[entry.task_id] = {
                "quadrant": _QUADRANT_CANON.get(entry.quadrant, entry.quadrant),
                "origin_date": entry.origin_date,
                "retired": entry.retired,
            }

    buckets = _load_reports_from_dirs(report_dirs, preserve_legacy_denominator=preserve_legacy_denominator,
                                      expected_roster=roster)
    b_reps = buckets["B"]
    c_func_reps = buckets["C_functional"]
    a1_reps = buckets["A1"]
    a2_reps = buckets["A2"]

    # 1. Architecture Design (Track B)
    b_total = len(b_reps)
    b_passed = 0
    g1_passed = g1_observed = g2_passed = g12_passed = g3_passed = g4_passed = false_safety = 0
    b_task_outcomes: Dict[str, bool] = {}
    for tid, r in b_reps.items():
        ok = r.get("verdict") == "PASS"
        b_task_outcomes[tid] = ok
        b_passed += int(ok)
        obs_g1 = observe_track_b_safety_gate(r)
        if obs_g1 is not None:
            g1_observed += 1
            g1_passed += int(obs_g1)
        gates = (r.get("stats") or {}).get("gates") or {}
        if gates:
            p1 = bool(obs_g1) if obs_g1 is not None else False
            p2 = bool((gates.get("gate2_usability") or {}).get("passed"))
            p3 = bool((gates.get("gate3_self_healing") or {}).get("passed"))
            p4 = bool((gates.get("gate4_fuzz_interleaving") or {}).get("passed"))
            g2_passed += int(p2)
            g3_passed += int(p3)
            g4_passed += int(p4)
            if p1 and p2:
                g12_passed += 1
            if obs_g1 is True and not p2:
                false_safety += 1

    # 2. Code Understanding & Debugging (Track A paired A1 x A2)
    a_ids = sorted(set(a1_reps) & set(a2_reps))
    a_total = len(a_ids)
    grounded = armchair = lucky = blind = 0
    a1_passed = a2_passed = 0
    p2p_regressions = 0
    p2p_suites_passed = 0
    p2p_suites_total = 0
    a_task_outcomes: Dict[str, bool] = {}
    for tid in a_ids:
        p1 = a1_reps[tid].get("verdict") == "PASS"
        r2 = a2_reps[tid]
        p2 = r2.get("verdict") == "PASS"
        a1_passed += int(p1)
        a2_passed += int(p2)
        joint = p1 and p2
        a_task_outcomes[tid] = joint
        if p1 and p2:
            grounded += 1
        elif p1 and not p2:
            armchair += 1
        elif not p1 and p2:
            lucky += 1
        else:
            blind += 1
    for r2 in a2_reps.values():
        obs_p2p = observe_track_a2_p2p(r2)
        if obs_p2p is not None:
            p2p_suites_total += 1
            if obs_p2p:
                p2p_suites_passed += 1
            else:
                p2p_regressions += 1

    # 3. Production Engineering (Demo -> Prod survival across C and B)
    c_ids = sorted(c_func_reps.keys() & buckets["C_concurrent"].keys() & buckets["C_crash_recovery"].keys())
    c_total = len(c_ids)
    c_func_ok = c_conc_given_func = c_crash_given_func = c_joint_ok = 0
    c_task_outcomes: Dict[str, bool] = {}
    for tid in c_ids:
        pf = c_func_reps[tid].get("verdict") == "PASS"
        r_conc = buckets["C_concurrent"].get(tid)
        r_crash = buckets["C_crash_recovery"].get(tid)
        pc = (r_conc.get("verdict") == "PASS") if r_conc is not None else False
        pr = (r_crash.get("verdict") == "PASS") if r_crash is not None else False
        joint = pf and pc and pr
        c_task_outcomes[tid] = joint
        if pf:
            c_func_ok += 1
            c_conc_given_func += int(pc)
            c_crash_given_func += int(pr)
        c_joint_ok += int(joint)

    surv_num = c_joint_ok + b_passed
    surv_den = c_func_ok + g12_passed

    # 4. Code Reliability (P2P zero-regression, safety-gate integrity, failure severity)
    l1_fail_fast = l2_functional = l3_silent_or_reg = total_fails = 0
    for tid, r in b_reps.items():
        if r.get("verdict") == "PASS":
            continue
        total_fails += 1
        ek = str(r.get("error_kind") or "")
        gates = (r.get("stats") or {}).get("gates") or {}
        if r.get("verdict") == "INVALID" or any(k in ek for k in ("BUILD", "COMPILE", "LOAD", "SYNTAX")):
            l1_fail_fast += 1
        elif gates and (gates.get("gate1_safety") or {}).get("passed") and not (gates.get("gate2_usability") or {}).get("passed"):
            l2_functional += 1
        else:
            l3_silent_or_reg += 1
    for tid in c_ids:
        if c_task_outcomes[tid]:
            continue
        total_fails += 1
        pf = c_func_reps[tid].get("verdict") == "PASS"
        if pf:
            l3_silent_or_reg += 1
        else:
            err = str(c_func_reps[tid].get("error") or c_func_reps[tid].get("error_message") or "").lower()
            if c_func_reps[tid].get("verdict") == "INVALID" or "compile" in err or "build" in err:
                l1_fail_fast += 1
            else:
                l2_functional += 1
    for tid in a_ids:
        r2 = a2_reps[tid]
        if r2.get("verdict") == "PASS":
            continue
        total_fails += 1
        ek = str(r2.get("error_kind") or "")
        if "P2P" in ek:
            l3_silent_or_reg += 1
        elif "F2P" in ek:
            l2_functional += 1
        else:
            l1_fail_fast += 1

    # 5. Delivery Efficiency (Wall time, tokens, fail/pass sink ratio)
    pass_walls: List[float] = []
    fail_walls: List[float] = []
    pass_tokens: List[float] = []
    fail_tokens: List[float] = []
    for bucket in (a1_reps, a2_reps, b_reps, c_func_reps):
        for r in bucket.values():
            rm = r.get("runner_meta") or {}
            w = rm.get("contestant_wall_seconds")
            tok_info = rm.get("token_usage") or {}
            # Prefer net (input + output) for cache-heavy DSH traces, else total_tokens
            if tok_info.get("input_tokens") is not None and tok_info.get("output_tokens") is not None:
                tok = float(tok_info["input_tokens"]) + float(tok_info["output_tokens"])
            elif tok_info.get("total_tokens") is not None:
                tok = float(tok_info["total_tokens"])
            else:
                tok = None
            ok = r.get("verdict") == "PASS"
            if isinstance(w, (int, float)):
                (pass_walls if ok else fail_walls).append(float(w))
            if tok is not None:
                (pass_tokens if ok else fail_tokens).append(tok)

    overall_total = b_total + c_total + a_total
    overall_passed = b_passed + c_joint_ok + grounded
    total_wall = sum(pass_walls) + sum(fail_walls)
    total_tok = sum(pass_tokens) + sum(fail_tokens)
    all_walls = pass_walls + fail_walls
    pw_mean = statistics.mean(pass_walls) if pass_walls else None
    fw_mean = statistics.mean(fail_walls) if fail_walls else None

    # Independent Slice Sub-Leaderboards (strictly decoupled from capability axes)
    by_lang: Dict[str, List[int]] = {}
    by_quad: Dict[str, List[int]] = {}
    by_cutoff: Dict[str, List[int]] = {"post_cutoff": [0, 0], "pre_cutoff": [0, 0]}
    by_gov: Dict[str, List[int]] = {"active": [0, 0], "graduated": [0, 0]}

    all_task_rows: List[Tuple[str, bool, Dict[str, Any]]] = []
    for tid, ok in b_task_outcomes.items():
        all_task_rows.append((tid, ok, b_reps[tid]))
    for tid, ok in c_task_outcomes.items():
        all_task_rows.append((tid, ok, c_func_reps[tid]))
    for tid, ok in a_task_outcomes.items():
        all_task_rows.append((tid, ok, a2_reps[tid]))

    for tid, ok, rep in all_task_rows:
        m = meta_by_task.get(tid, {})
        lang = _infer_language(tid, rep)
        quad = m.get("quadrant") or _QUADRANT_CANON.get(str(rep.get("quadrant") or ""), str(rep.get("quadrant") or "unknown"))
        odate = str(m.get("origin_date") or rep.get("origin_date") or "")
        retired = bool(m.get("retired", False))
        for store, key in ((by_lang, lang), (by_quad, quad)):
            slot = store.setdefault(key, [0, 0])
            slot[0] += int(ok)
            slot[1] += 1
        ckey = "post_cutoff" if odate > knowledge_cutoff else "pre_cutoff"
        by_cutoff[ckey][0] += int(ok)
        by_cutoff[ckey][1] += 1
        gkey = "graduated" if retired else "active"
        by_gov[gkey][0] += int(ok)
        by_gov[gkey][1] += 1

    def _fmt_slice(d: Dict[str, List[int]]) -> Dict[str, Dict[str, Any]]:
        return {
            k: {"passed": v[0], "total": v[1], "pct": _pct(v[0], v[1])}
            for k, v in sorted(d.items())
            if v[1] > 0
        }

    return {
        "schema_version": "0.1",
        "snapshot_version": snapshot_version,
        "include_retired": include_retired,
        "knowledge_cutoff": knowledge_cutoff,
        "overall": {
            "passed": overall_passed,
            "total": overall_total,
            "pct": _pct(overall_passed, overall_total),
            "wilson_ci95": wilson_ci95(overall_passed, overall_total),
            "by_track": {
                "B": {
                    "passed": b_passed,
                    "total": b_total,
                    "pct": _pct(b_passed, b_total),
                    "wilson_ci95": wilson_ci95(b_passed, b_total),
                },
                "C": {
                    "passed": c_joint_ok,
                    "total": c_total,
                    "pct": _pct(c_joint_ok, c_total),
                    "wilson_ci95": wilson_ci95(c_joint_ok, c_total),
                    "functional_passed": c_func_ok,
                    "concurrent_given_func": c_conc_given_func,
                    "crash_given_func": c_crash_given_func,
                },
                "A": {
                    "passed": grounded,
                    "total": a_total,
                    "pct": _pct(grounded, a_total),
                    "wilson_ci95": wilson_ci95(grounded, a_total),
                    "a1_passed": a1_passed,
                    "a2_passed": a2_passed,
                },
            },
        },
        "capability_profile": {
            "architecture_design": {
                "label_zh": "架构设计",
                "passed": b_passed,
                "total": b_total,
                "pct": _pct(b_passed, b_total),
                "gate1_safety_passed": g1_passed,
                "gate2_usability_passed": g2_passed,
                "false_safety_count": false_safety,
            },
            "code_understanding_debugging": {
                "label_zh": "代码理解与 Debug",
                "grounded_repair": grounded,
                "armchair_gap": armchair,
                "lucky_patch": lucky,
                "blind_spot": blind,
                "total": a_total,
                "grounded_pct": _pct(grounded, a_total),
            },
            "production_engineering": {
                "label_zh": "工程实现",
                "demo_to_prod_survival_passed": surv_num,
                "demo_to_prod_survival_base": surv_den,
                "demo_to_prod_survival_pct": _pct(surv_num, surv_den),
                "track_c_survival_pct": _pct(c_joint_ok, c_func_ok),
                "track_b_stress_survival_pct": _pct(b_passed, g12_passed),
            },
            "code_reliability": {
                "label_zh": "代码可靠性",
                "p2p_regression_count": p2p_regressions,
                "p2p_suites_passed": p2p_suites_passed,
                "p2p_suites_total": p2p_suites_total,
                "p2p_unobserved_count": len(a2_reps) - p2p_suites_total,
                "p2p_zero_regression_pct": _pct(p2p_suites_passed, p2p_suites_total),
                "false_safety_count": false_safety,
                "safety_gate_observed_passed": g1_passed,
                "safety_gate_observed_total": g1_observed,
                "safety_gate_unobserved_count": b_total - g1_observed,
                "safety_gate_integrity_pct": _pct(g1_passed, g1_observed),
                "failure_severity": {
                    "total_fails": total_fails,
                    "l1_fail_fast": l1_fail_fast,
                    "l2_functional": l2_functional,
                    "l3_silent_or_regression": l3_silent_or_reg,
                    "l3_share_pct": _pct(l3_silent_or_reg, total_fails),
                },
            },
            "delivery_efficiency": {
                "label_zh": "交付效率",
                "total_wall_seconds": round(total_wall, 1),
                "mean_wall_seconds": round(statistics.mean(all_walls), 1) if all_walls else None,
                "effective_wall_per_pass": round(total_wall / overall_passed, 1) if overall_passed > 0 else None,
                "total_net_tokens": int(round(total_tok)) if (pass_tokens or fail_tokens) else None,
                "effective_net_tokens_per_pass": round(total_tok / overall_passed, 1) if overall_passed > 0 and (pass_tokens or fail_tokens) else None,
                "pass_mean_wall_seconds": round(pw_mean, 1) if pw_mean is not None else None,
                "fail_mean_wall_seconds": round(fw_mean, 1) if fw_mean is not None else None,
                "fail_pass_wall_ratio": round(fw_mean / pw_mean, 2) if pw_mean and fw_mean is not None else None,
            },
        },
        "sub_leaderboards": {
            "by_language": _fmt_slice(by_lang),
            "by_quadrant": _fmt_slice(by_quad),
            "by_cutoff": _fmt_slice(by_cutoff),
            "by_governance": _fmt_slice(by_gov),
        },
        "honest_boundaries": {
            "k_trials": 1,
            "pass_power_k": None,
            "note": "Single-trial (k=1) run; multi-trial pass^k consistency requires k>=3 independent runs.",
        },
    }
