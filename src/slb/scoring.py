"""Benchmark summary & leaderboard aggregation: family macro-average and Full/Post-Cutoff dual views.

Implements Proposal v1.0 §5.4 & §6.2:
- Per-track Verified Resolution Rate aggregated via Family Macro-Average:
      Score = (1 / |F|) * sum_{f in F} ( (1 / |T_f|) * sum_{t in T_f} s_t )
  where s_t = 1 iff verdict == "PASS" else 0.
- Full Snapshot vs Post-Cutoff dual view (`origin_date > knowledge_cutoff` using exact YYYY-MM-DD ISO dates).
- Strict per-track & per-profile coverage validation: rejects missing required proof tags (e.g. A2
  missing F2P/P2P or having F2P(0/0), A1 missing A1_CERTIFIED or zero pos/neg, wrong-track tags like
  EXHAUSTIVE on A2, duplicate coverage categories, or malformed tokens). Marked v2 design-kernel
  and HTTP reports must also match their verifier's format-specific proof schema.
- Optional joint scoring: require every configured Track C profile or both Track A parts before
  counting a task, with full scores only when all required reports PASS.
- Roster & revision content binding: validates `family`, `origin_date`, `tier`, `quadrant`, and
  `content_sha256` (preventing stale pre-revision reports from masquerading under a new snapshot),
  and `task_format` when specified by the roster.
- Explicit reporting of `summary_scope` (`local_reports` vs `verified_snapshot`), `official_eligible`
  (rejecting `trusted_local_subprocess` and `policy_overridden`), `INCONCLUSIVE` rate, `INFRA_ERROR`
  count, and `CANDIDATE_DEADLINE_VIOLATION` count.
"""

from __future__ import annotations

import math
import re
import statistics
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union, TYPE_CHECKING

from slb.core import MAX_IR_FILE_BYTES, parse_json_str
from slb.stats import wilson_ci95
from slb.core import TerminationReason, Verdict

if TYPE_CHECKING:
    from slb.snapshot import BenchmarkSnapshot

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EXHAUSTIVE_PROFILE_RE = re.compile(
    r"^EXHAUSTIVE_PROFILE\(include_time=(True|False),include_same_tick_event=(True|False)\)$"
)
_OPEN_EXHAUSTIVE_PROFILE_RE = re.compile(
    r"^OPEN_EXHAUSTIVE_PROFILE\(include_time=(True|False),include_same_tick_event=(True|False)\)$"
)
_BOUNDED_DEPTH_RE = re.compile(r"^BOUNDED_DEPTH\((\d+)\)$")
_BOUNDED_DEPTH_PROFILE_RE = re.compile(
    r"^BOUNDED_DEPTH_PROFILE\((\d+),include_time=(True|False),include_same_tick_event=(True|False)\)$"
)
_OPEN_BOUNDED_DEPTH_RE = re.compile(r"^OPEN_BOUNDED_DEPTH\((\d+)\)$")
_OPEN_BOUNDED_DEPTH_PROFILE_RE = re.compile(
    r"^OPEN_BOUNDED_DEPTH_PROFILE\((\d+),include_time=(True|False),include_same_tick_event=(True|False)\)$"
)
_OPEN_GATE_TOKENS = frozenset(
    {"GATE_SAFETY", "GATE_ANTI_OVER_DEFENSE", "GATE_SELF_HEALING", "GATE_PARSIMONY"}
)
_SAMPLED_RE = re.compile(r"^SAMPLED\((\d+)\)$")
_CANONICAL_SAMPLED_RE = re.compile(r"^SAMPLED\([1-9][0-9]*\)$")
_SAMPLED_PROFILE_RE = re.compile(
    r"^SAMPLED_PROFILE\((\d+),include_time=(True|False),include_same_tick_event=(True|False)\)$"
)
_CONCURRENT_COV_RE = re.compile(r"^CONCURRENT_SAMPLED\((\d+),max_in_flight=(\d+)\)$")
_CRASH_COV_RE = re.compile(r"^CRASH_RECOVERY\((\d+)/(\d+)\)$")
_A1_COV_RE = re.compile(r"^A1_CERTIFIED\(pos=(\d+),neg=(\d+),unknown_excluded=(\d+)(?:,sm_reconstructed=true)?\)$")
_A1_EXEC_REPRO_COV_RE = re.compile(r"^A1_CERTIFIED\(pos=(\d+),neg=(\d+),unknown_excluded=(\d+),mode=exec_repro\)$")
_A1_REPRO_GATE_RE = re.compile(r"^A1_REPRO\(base=FAIL,fixed=PASS,neutral=FAIL\)$")
_A2_COV_RE = re.compile(r"^A2_(F2P|P2P)\((\d+)/(\d+)\)$")

_VALID_TRACKS = frozenset({"B", "C", "A1", "A2"})
_VALID_TRACK_C_PROFILES = frozenset({"sequential", "concurrent", "crash_recovery"})
DEFAULT_TRACK_C_JOINT_PROFILES: Tuple[str, ...] = ("sequential", "concurrent", "crash_recovery")
_TRACK_B_KERNEL_FORMAT = "v2_design_kernel"
_TRACK_B_KERNEL_GATES = (
    "gate1_safety",
    "gate2_usability",
    "gate3_self_healing",
    "gate4_fuzz_interleaving",
)
_TRACK_C_HTTP_FORMAT = "v2_http_sqlite"
_TRACK_C_PROGRAM_FORMAT = "v2_cli_daemon"
_TRACK_C_V2_FORMATS = frozenset({_TRACK_C_HTTP_FORMAT, _TRACK_C_PROGRAM_FORMAT})
_TRACK_C_HTTP_TO_LEGACY_PROFILE = {
    "functional": "sequential",
    "concurrent": "concurrent",
    "crash_recovery": "crash_recovery",
}
_TRACK_A_PAIRED_FORMAT = "v2_paired_a"
_TRACK_A_PARTS: Tuple[str, ...] = ("A1", "A2")
_VALID_VERDICTS = frozenset(v.value for v in Verdict)
_VALID_TERMINATIONS = frozenset(t.value for t in TerminationReason)


def parse_strict_iso_date(raw: Any, label: str) -> date:
    """Strictly parse canonical `YYYY-MM-DD` dates (rejects week-dates like `2026-W01-1` and padding)."""
    if not isinstance(raw, str) or not _ISO_DATE_RE.fullmatch(raw):
        raise ValueError(f"{label} must be an exact YYYY-MM-DD date string, got {raw!r}")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid calendar date for {label}: {raw!r}") from exc


def _require_canonical_str(rep: Mapping[str, Any], key: str, index: int) -> str:
    val = rep.get(key)
    if not isinstance(val, str) or not val or val != val.strip():
        raise ValueError(
            f"Report #{index} field {key!r} must be a non-empty string without leading/trailing whitespace, got {val!r}"
        )
    return val


_VALID_OPEN_GATES = frozenset({"safety", "anti_over_defense", "self_healing", "parsimony"})
_VALID_GATE_STATUSES = frozenset({"PASS", "FAIL", "NOT_RUN"})


def _validate_coverage_by_track(
    *,
    track: str,
    profile: Optional[str],
    verification_mode: Optional[str],
    verdict: str,
    coverage: List[str],
    index: int,
    a1_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Strictly parse & validate coverage tokens according to `(track, profile, verification_mode, verdict)`."""
    seen_categories: Set[str] = set()
    parsed: Dict[str, Any] = {}

    def _add_cat(cat: str, tok: str) -> None:
        if cat in seen_categories:
            raise ValueError(f"Report #{index} contains duplicate coverage category {cat!r} ({tok!r})")
        seen_categories.add(cat)

    if track == "B":
        for tok in coverage:
            if tok == "EXHAUSTIVE" or _EXHAUSTIVE_PROFILE_RE.fullmatch(tok):
                _add_cat("EXHAUSTIVE", tok)
                parsed["exhaustive"] = True
            elif tok == "OPEN_EXHAUSTIVE":
                _add_cat("OPEN_EXHAUSTIVE", tok)
                parsed["open_exhaustive"] = True
                parsed["open_exhaustive_full"] = True
            elif _OPEN_EXHAUSTIVE_PROFILE_RE.fullmatch(tok):
                _add_cat("OPEN_EXHAUSTIVE", tok)
                parsed["open_exhaustive"] = True
                parsed["open_exhaustive_full"] = False
            elif (m := _BOUNDED_DEPTH_RE.fullmatch(tok)) or (m := _BOUNDED_DEPTH_PROFILE_RE.fullmatch(tok)):
                depth = int(m.group(1))
                if depth < 1:
                    raise ValueError(f"Report #{index} has invalid bounded depth {tok!r}")
                _add_cat("BOUNDED_DEPTH", tok)
                parsed["bounded_depth"] = depth
            elif (m := _OPEN_BOUNDED_DEPTH_RE.fullmatch(tok)) or (
                m := _OPEN_BOUNDED_DEPTH_PROFILE_RE.fullmatch(tok)
            ):
                depth = int(m.group(1))
                if depth < 1:
                    raise ValueError(f"Report #{index} has invalid open bounded depth {tok!r}")
                _add_cat("OPEN_BOUNDED_DEPTH", tok)
                parsed["open_bounded_depth"] = depth
            elif tok in _OPEN_GATE_TOKENS:
                _add_cat(tok, tok)
                parsed[tok.lower()] = True
            elif (m := _SAMPLED_RE.fullmatch(tok)) or (m := _SAMPLED_PROFILE_RE.fullmatch(tok)):
                n = int(m.group(1))
                if n < 1:
                    raise ValueError(f"Report #{index} has invalid sampled count {tok!r}")
                _add_cat("SAMPLED", tok)
                parsed["sampled"] = n
            else:
                raise ValueError(f"Report #{index} has unsupported Track B coverage token {tok!r}")

        has_open_tokens = any(
            k in seen_categories for k in ("OPEN_EXHAUSTIVE", "OPEN_BOUNDED_DEPTH", *_OPEN_GATE_TOKENS)
        )
        has_exact_tokens = any(k in seen_categories for k in ("EXHAUSTIVE", "BOUNDED_DEPTH", "SAMPLED"))
        is_open = verification_mode == "open_design" or has_open_tokens
        if verification_mode in ("exact", "v2_design_kernel") and has_open_tokens:
            raise ValueError(
                f"Report #{index} {verification_mode} Track B cannot declare open_design coverage tokens: {coverage!r}"
            )
        if is_open and has_exact_tokens:
            raise ValueError(
                f"Report #{index} open_design Track B forbids exact/sampled coverage tokens: {coverage!r}"
            )
        if is_open:
            parsed["is_open_design"] = True
        if verdict == Verdict.PASS.value and is_open:
            if not parsed.get("open_exhaustive_full"):
                raise ValueError(
                    f"Report #{index} open_design Track B PASS requires full OPEN_EXHAUSTIVE coverage, got {coverage!r}"
                )
            if not _OPEN_GATE_TOKENS.issubset(seen_categories):
                missing_gates = sorted(_OPEN_GATE_TOKENS - seen_categories)
                raise ValueError(
                    f"Report #{index} open_design Track B PASS missing gate tokens: {missing_gates}"
                )

    elif track == "C":
        eff_prof = profile or "sequential"
        if eff_prof == "sequential":
            for tok in coverage:
                if (m := _BOUNDED_DEPTH_RE.fullmatch(tok)) or (m := _BOUNDED_DEPTH_PROFILE_RE.fullmatch(tok)):
                    depth = int(m.group(1))
                    if depth < 1:
                        raise ValueError(f"Report #{index} has invalid Track C bounded depth {tok!r}")
                    _add_cat("BOUNDED_DEPTH", tok)
                    parsed["bounded_depth"] = depth
                elif (m := _SAMPLED_RE.fullmatch(tok)) or (m := _SAMPLED_PROFILE_RE.fullmatch(tok)):
                    n = int(m.group(1))
                    if n < 1:
                        raise ValueError(f"Report #{index} has invalid Track C sampled count {tok!r}")
                    _add_cat("SAMPLED", tok)
                    parsed["sampled"] = n
                else:
                    raise ValueError(
                        f"Report #{index} has unsupported Track C sequential coverage token {tok!r}"
                    )
        elif eff_prof == "concurrent":
            for tok in coverage:
                m = _CONCURRENT_COV_RE.fullmatch(tok)
                if m is None:
                    raise ValueError(
                        f"Report #{index} has unsupported Track C concurrent coverage token {tok!r}"
                    )
                ep_n = int(m.group(1))
                mif = int(m.group(2))
                if ep_n < 1 or mif < 2:
                    raise ValueError(f"Report #{index} has malformed concurrent coverage {tok!r}")
                _add_cat("CONCURRENT_SAMPLED", tok)
                parsed["concurrent_episodes"] = ep_n
                parsed["max_in_flight"] = mif
            if verdict == Verdict.PASS.value and "CONCURRENT_SAMPLED" not in seen_categories:
                raise ValueError(f"Report #{index} Track C concurrent PASS requires CONCURRENT_SAMPLED(...)")
        elif eff_prof == "crash_recovery":
            for tok in coverage:
                m = _CRASH_COV_RE.fullmatch(tok)
                if m is None:
                    raise ValueError(
                        f"Report #{index} has unsupported Track C crash_recovery coverage token {tok!r}"
                    )
                passed_sc = int(m.group(1))
                req_sc = int(m.group(2))
                if req_sc < 1 or passed_sc > req_sc:
                    raise ValueError(f"Report #{index} has malformed recovery coverage {tok!r}")
                if verdict == Verdict.PASS.value and passed_sc != req_sc:
                    raise ValueError(
                        f"Report #{index} has incoherent PASS with incomplete recovery coverage {tok!r}"
                    )
                _add_cat("CRASH_RECOVERY", tok)
                parsed["crash_passed"] = passed_sc
                parsed["crash_required"] = req_sc
            if verdict == Verdict.PASS.value and "CRASH_RECOVERY" not in seen_categories:
                raise ValueError(f"Report #{index} Track C crash_recovery PASS requires CRASH_RECOVERY(p/r)")

    elif track == "A1":
        is_exec_repro = a1_mode == "exec_repro"
        for tok in coverage:
            m_a1 = _A1_EXEC_REPRO_COV_RE.fullmatch(tok) if is_exec_repro else _A1_COV_RE.fullmatch(tok)
            if m_a1 is not None:
                pos_n, neg_n, unk_n = int(m_a1.group(1)), int(m_a1.group(2)), int(m_a1.group(3))
                _add_cat("A1_CERTIFIED", tok)
                parsed["a1_pos"] = pos_n
                parsed["a1_neg"] = neg_n
                parsed["a1_unknown_excluded"] = unk_n
            elif is_exec_repro and _A1_REPRO_GATE_RE.fullmatch(tok) is not None:
                _add_cat("A1_REPRO", tok)
                parsed["a1_repro_verified"] = True
            elif (not is_exec_repro) and (m_s := _SAMPLED_RE.fullmatch(tok)) is not None:
                _add_cat("SAMPLED", tok)
                parsed["sampled"] = int(m_s.group(1))
            else:
                raise ValueError(f"Report #{index} has unsupported Track A1 coverage token {tok!r}")
        if "A1_CERTIFIED" in seen_categories and "SAMPLED" in seen_categories:
            if parsed["sampled"] != parsed["a1_pos"] + parsed["a1_neg"]:
                raise ValueError(
                    f"Report #{index} Track A1 SAMPLED({parsed['sampled']}) contradicts A1_CERTIFIED(pos+neg={parsed['a1_pos'] + parsed['a1_neg']})"
                )
        if verdict == Verdict.PASS.value:
            if "A1_CERTIFIED" not in seen_categories:
                raise ValueError(f"Report #{index} Track A1 PASS requires A1_CERTIFIED(pos=...,neg=...,unknown_excluded=...)")
            if is_exec_repro:
                if "A1_REPRO" not in seen_categories:
                    raise ValueError(
                        f"Report #{index} Track A1 exec_repro PASS requires A1_REPRO(base=FAIL,fixed=PASS,neutral=FAIL)"
                    )
                if parsed["a1_pos"] < 3 or parsed["a1_neg"] < 3:
                    raise ValueError(
                        f"Report #{index} Track A1 exec_repro PASS requires pos >= 3 and neg >= 3 "
                        f"(got pos={parsed['a1_pos']}, neg={parsed['a1_neg']})"
                    )
            elif parsed["a1_pos"] < 1 or parsed["a1_neg"] < 1:
                raise ValueError(
                    f"Report #{index} Track A1 PASS requires pos >= 1 and neg >= 1 (got pos={parsed['a1_pos']}, neg={parsed['a1_neg']})"
                )

    elif track == "A2":
        for tok in coverage:
            m_a2 = _A2_COV_RE.fullmatch(tok)
            if m_a2 is None:
                raise ValueError(f"Report #{index} has unsupported Track A2 coverage token {tok!r}")
            kind = m_a2.group(1)  # F2P | P2P
            passed_n = int(m_a2.group(2))
            total_n = int(m_a2.group(3))
            if passed_n > total_n:
                raise ValueError(f"Report #{index} has malformed A2 coverage {tok!r}")
            if kind == "F2P" and total_n < 1:
                raise ValueError(f"Report #{index} Track A2 requires F2P total >= 1, got {tok!r}")
            if verdict == Verdict.PASS.value and passed_n != total_n:
                raise ValueError(
                    f"Report #{index} has incoherent PASS with incomplete A2 coverage {tok!r}"
                )
            _add_cat(f"A2_{kind}", tok)
            parsed[f"a2_{kind.lower()}_passed"] = passed_n
            parsed[f"a2_{kind.lower()}_total"] = total_n
        if verdict == Verdict.PASS.value:
            if "A2_F2P" not in seen_categories or "A2_P2P" not in seen_categories:
                raise ValueError(
                    f"Report #{index} Track A2 PASS requires both A2_F2P(n/n) and A2_P2P(m/m), got {coverage!r}"
                )

    return parsed


def _validate_v2_sampled_coverage(coverage: List[str], verdict: str, label: str, index: int) -> None:
    if any(not _CANONICAL_SAMPLED_RE.fullmatch(tok) for tok in coverage):
        raise ValueError(f"Report #{index} {label} only supports canonical SAMPLED(n) coverage, got {coverage!r}")
    if verdict == Verdict.PASS.value and len(coverage) != 1:
        raise ValueError(f"Report #{index} {label} PASS requires exactly one SAMPLED(n) coverage token")


def _validate_kernel_pass(rep: Mapping[str, Any], sampled: int, index: int) -> None:
    stats = rep.get("stats")
    if not isinstance(stats, Mapping) or stats.get("verification") != "DESIGN_4GATE_VERIFIED":
        raise ValueError(f"Report #{index} v2 Track B PASS requires stats.verification=DESIGN_4GATE_VERIFIED")
    gates = stats.get("gates")
    if not isinstance(gates, Mapping) or set(gates) != set(_TRACK_B_KERNEL_GATES):
        raise ValueError(f"Report #{index} v2 Track B PASS requires the four design verification gates")
    for name in _TRACK_B_KERNEL_GATES:
        gate = gates[name]
        checks = gate.get("checks_run") if isinstance(gate, Mapping) else None
        if (
            not isinstance(gate, Mapping)
            or gate.get("passed") is not True
            or type(checks) is not int
            or checks < 1
            or gate.get("failure") is not None
            or gate.get("counterexample") is not None
        ):
            raise ValueError(f"Report #{index} v2 Track B PASS requires a successful result for gate {name!r}")
    if gates["gate4_fuzz_interleaving"]["checks_run"] != sampled:
        raise ValueError(f"Report #{index} v2 Track B SAMPLED({sampled}) contradicts gate4_fuzz_interleaving.checks_run")


def _validate_report(rep: Mapping[str, Any], index: int) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    if not isinstance(rep, Mapping):
        raise ValueError(f"Report #{index} must be a JSON object")

    task_id = _require_canonical_str(rep, "task_id", index)
    track = _require_canonical_str(rep, "track", index)
    origin_date = _require_canonical_str(rep, "origin_date", index)
    family = _require_canonical_str(rep, "family", index)
    verdict = _require_canonical_str(rep, "verdict", index)
    termination_reason = _require_canonical_str(rep, "termination_reason", index)

    if track not in _VALID_TRACKS:
        raise ValueError(f"Report #{index} has unsupported track {track!r}; expected one of {sorted(_VALID_TRACKS)}")
    if verdict not in _VALID_VERDICTS:
        raise ValueError(f"Report #{index} has invalid verdict {verdict!r}")
    if termination_reason not in _VALID_TERMINATIONS:
        raise ValueError(f"Report #{index} has invalid termination_reason {termination_reason!r}")
    parse_strict_iso_date(origin_date, f"report[{index}].origin_date")

    profile: Optional[str] = None
    if "profile" in rep and rep["profile"] is not None:
        profile = _require_canonical_str(rep, "profile", index)
        if track != "C":
            raise ValueError(f"Report #{index} track {track!r} must not declare Track C profile {profile!r}")
        if profile not in _VALID_TRACK_C_PROFILES:
            raise ValueError(
                f"Report #{index} has unsupported Track C profile {profile!r}; "
                f"expected one of {sorted(_VALID_TRACK_C_PROFILES)}"
            )

    task_format = rep.get("task_format")
    if task_format == _TRACK_B_KERNEL_FORMAT and track != "B":
        raise ValueError(f"Report #{index} task_format={task_format!r} requires track='B'")
    if task_format == _TRACK_A_PAIRED_FORMAT and track not in _TRACK_A_PARTS:
        raise ValueError(f"Report #{index} task_format={task_format!r} requires track='A1' or 'A2'")

    http_profile: Optional[str] = None
    if task_format == _TRACK_C_HTTP_FORMAT or "http_profile" in rep:
        if track != "C" or task_format != _TRACK_C_HTTP_FORMAT:
            raise ValueError(
                f"Report #{index} http_profile is only valid for track='C' with task_format={_TRACK_C_HTTP_FORMAT!r}"
            )
        http_profile = _require_canonical_str(rep, "http_profile", index)
        legacy_profile = _TRACK_C_HTTP_TO_LEGACY_PROFILE.get(http_profile)
        if legacy_profile is None:
            raise ValueError(
                f"Report #{index} has unsupported Track C http_profile {http_profile!r}; "
                f"expected one of {sorted(_TRACK_C_HTTP_TO_LEGACY_PROFILE)}"
            )
        if profile != legacy_profile:
            raise ValueError(
                f"Report #{index} Track C http_profile={http_profile!r} requires explicit "
                f"profile={legacy_profile!r}, got {profile!r}"
            )

    program_profile: Optional[str] = None
    if task_format == _TRACK_C_PROGRAM_FORMAT or "program_profile" in rep:
        if track != "C" or task_format != _TRACK_C_PROGRAM_FORMAT:
            raise ValueError(
                f"Report #{index} program_profile is only valid for track='C' with task_format={_TRACK_C_PROGRAM_FORMAT!r}"
            )
        program_profile = _require_canonical_str(rep, "program_profile", index)
        legacy_profile = _TRACK_C_HTTP_TO_LEGACY_PROFILE.get(program_profile)
        if legacy_profile is None:
            raise ValueError(
                f"Report #{index} has unsupported Track C program_profile {program_profile!r}; "
                f"expected one of {sorted(_TRACK_C_HTTP_TO_LEGACY_PROFILE)}"
            )
        if profile != legacy_profile:
            raise ValueError(
                f"Report #{index} Track C program_profile={program_profile!r} requires explicit "
                f"profile={legacy_profile!r}, got {profile!r}"
            )

    verification_mode: Optional[str] = None
    if "verification_mode" in rep and rep["verification_mode"] is not None:
        verification_mode = _require_canonical_str(rep, "verification_mode", index)
        if track != "B":
            raise ValueError(
                f"Report #{index} track {track!r} must not declare verification_mode {verification_mode!r}"
            )
        if verification_mode not in ("exact", "open_design", "v2_design_kernel"):
            raise ValueError(
                f"Report #{index} has unsupported verification_mode {verification_mode!r}; expected 'exact', 'open_design', or 'v2_design_kernel'"
            )

    coverage = rep.get("coverage", [])
    if not isinstance(coverage, list) or not all(isinstance(c, str) and c and c == c.strip() for c in coverage):
        raise ValueError(f"Report #{index} coverage must be a list of non-empty strings, got {coverage!r}")

    a1_mode = rep.get("a1_mode")
    if a1_mode is not None:
        if track != "A1" or a1_mode not in ("state_machine", "exec_repro"):
            raise ValueError(f"Report #{index} has invalid a1_mode {a1_mode!r} for track {track!r}")

    parsed_cov = _validate_coverage_by_track(
        track=track,
        profile=profile,
        verification_mode=verification_mode,
        verdict=verdict,
        coverage=coverage,
        index=index,
        a1_mode=a1_mode,
    )

    if task_format == _TRACK_B_KERNEL_FORMAT:
        _validate_v2_sampled_coverage(coverage, verdict, "v2 Track B", index)
        if verdict == Verdict.PASS.value:
            _validate_kernel_pass(rep, parsed_cov["sampled"], index)
    elif http_profile == "functional":
        _validate_v2_sampled_coverage(coverage, verdict, "v2 HTTP Track C functional", index)
    elif program_profile == "functional":
        _validate_v2_sampled_coverage(coverage, verdict, "v2 Program Track C functional", index)

    is_open_report = bool(parsed_cov.get("is_open_design"))
    if "gates" in rep and rep["gates"] is not None:
        gates = rep["gates"]
        if not isinstance(gates, Mapping) or set(gates.keys()) != _VALID_OPEN_GATES:
            raise ValueError(
                f"Report #{index} gates must be a mapping with exact keys {sorted(_VALID_OPEN_GATES)}, got {gates!r}"
            )
        for gk, gv in gates.items():
            if not isinstance(gv, str) or gv not in _VALID_GATE_STATUSES:
                raise ValueError(f"Report #{index} gates[{gk!r}] has invalid status {gv!r}")

    # Validate coherent (verdict, termination_reason, coverage, gates) combinations
    if verdict == Verdict.PASS.value:
        if not coverage:
            raise ValueError(f"Report #{index} has verdict=PASS with empty coverage")
        if is_open_report:
            if termination_reason != TerminationReason.COMPLETED.value:
                raise ValueError(
                    f"Report #{index} open_design PASS requires termination_reason=COMPLETED, got {termination_reason!r}"
                )
            gates = rep.get("gates")
            if not isinstance(gates, Mapping) or any(gates.get(gk) != "PASS" for gk in _VALID_OPEN_GATES):
                raise ValueError(
                    f"Report #{index} open_design PASS requires all 4 gates == 'PASS', got {gates!r}"
                )
        elif termination_reason == TerminationReason.COMPLETED.value:
            pass
        elif (
            track == "B"
            and termination_reason == TerminationReason.CHECKER_BUDGET_EXCEEDED.value
            and "bounded_depth" in parsed_cov
        ):
            # Legitimate Track B bounded-depth PASS when non-wall cap hit AFTER min_depth met
            pass
        else:
            raise ValueError(
                f"Report #{index} has incoherent PASS with termination_reason={termination_reason!r} "
                f"and coverage={coverage!r}"
            )
    elif verdict == Verdict.FAIL.value:
        if termination_reason not in (
            TerminationReason.COUNTEREXAMPLE_FOUND.value,
            TerminationReason.CANDIDATE_DEADLINE_VIOLATION.value,
        ):
            raise ValueError(
                f"Report #{index} has incoherent FAIL with termination_reason={termination_reason!r}"
            )
    elif verdict == Verdict.INVALID.value:
        if termination_reason not in (
            TerminationReason.COMPLETED.value,
            TerminationReason.COUNTEREXAMPLE_FOUND.value,
        ):
            raise ValueError(
                f"Report #{index} has incoherent INVALID with termination_reason={termination_reason!r}"
            )
    elif verdict == Verdict.INCONCLUSIVE.value:
        if termination_reason not in (
            TerminationReason.CHECKER_BUDGET_EXCEEDED.value,
            TerminationReason.INFRA_ERROR.value,
        ):
            raise ValueError(
                f"Report #{index} has incoherent INCONCLUSIVE with termination_reason={termination_reason!r}"
            )

    if "score" in rep:
        expected_score = 1 if verdict == Verdict.PASS.value else 0
        raw_score = rep["score"]
        if isinstance(raw_score, bool) or raw_score != expected_score:
            raise ValueError(
                f"Report #{index} score={raw_score!r} contradicts verdict={verdict!r} (expected {expected_score})"
            )

    if "policy_overridden" in rep and not isinstance(rep["policy_overridden"], bool):
        raise ValueError(f"Report #{index} policy_overridden must be bool")
    if track == "A1" and a1_mode == "exec_repro" and verdict == Verdict.PASS.value:
        rb = rep.get("repro_breakdown")
        if (
            not isinstance(rb, Mapping)
            or rb.get("base_status") != "FAIL"
            or rb.get("fixed_status") != "PASS"
            or rb.get("neutral_status") != "FAIL"
            or not isinstance(rb.get("neutral_mutated_files"), list)
            or not rb.get("neutral_mutated_files")
        ):
            raise ValueError(
                f"Report #{index} Track A1 exec_repro PASS requires consistent repro_breakdown "
                "(base_status='FAIL', fixed_status='PASS', neutral_status='FAIL', non-empty neutral_mutated_files)"
            )
        sb_map = rep.get("scenario_breakdown")
        expected_total = parsed_cov["a1_pos"] + parsed_cov["a1_neg"]
        if (
            not isinstance(sb_map, Mapping)
            or len(sb_map) != expected_total
            or not all(
                isinstance(row, Mapping)
                and row.get("matched") is True
                and isinstance(row.get("expected"), Mapping)
                and row.get("expected") == row.get("submitted")
                for row in sb_map.values()
            )
        ):
            raise ValueError(
                f"Report #{index} Track A1 exec_repro PASS requires scenario_breakdown matching "
                f"all {expected_total} certified scenarios with expected == submitted and matched=True"
            )

    sandboxed_v2 = (
        task_format in (_TRACK_B_KERNEL_FORMAT, _TRACK_C_HTTP_FORMAT, _TRACK_C_PROGRAM_FORMAT)
        or (track == "A1" and a1_mode == "exec_repro")
    )
    if (sandboxed_v2 or "official_eligible" in rep) and not isinstance(rep.get("official_eligible"), bool):
        raise ValueError(f"Report #{index} official_eligible must be bool")
    if rep.get("official_eligible") is True and termination_reason == TerminationReason.INFRA_ERROR.value:
        raise ValueError(f"Report #{index} official_eligible=true cannot coexist with termination_reason=INFRA_ERROR")
    if sandboxed_v2 and rep["official_eligible"] and (
        rep.get("isolation_mode") != "official_isolated_docker" or rep.get("policy_overridden")
    ):
        raise ValueError(f"Report #{index} official_eligible=true requires official Docker isolation without overrides")

    out = dict(rep)
    out["task_id"] = task_id
    out["track"] = track
    if profile is not None:
        out["profile"] = profile
    out["origin_date"] = origin_date
    out["family"] = family
    out["verdict"] = verdict
    out["termination_reason"] = termination_reason
    out["coverage"] = list(coverage)
    return out, parsed_cov


def _compute_view(reports: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    verdict_counts = {v.value: 0 for v in Verdict}
    infra_error_count = 0
    deadline_violation_count = 0
    diagnostic_override_count = 0
    by_family: Dict[str, List[int]] = defaultdict(list)

    for rep in reports:
        v = rep["verdict"]
        verdict_counts[v] += 1
        s_t = 1 if v == Verdict.PASS.value else 0
        by_family[rep["family"]].append(s_t)
        tr = rep.get("termination_reason")
        if rep.get("_has_infra_error") is True or tr == TerminationReason.INFRA_ERROR.value:
            infra_error_count += 1
        if (
            rep.get("_has_deadline_violation") is True
            or tr == TerminationReason.CANDIDATE_DEADLINE_VIOLATION.value
        ):
            deadline_violation_count += 1
        if rep.get("policy_overridden") is True:
            diagnostic_override_count += 1

    total = len(reports)
    if total == 0:
        return {
            "task_count": 0,
            "family_count": 0,
            "family_macro_avg": None,
            "micro_avg": None,
            "micro_wilson_ci95": None,
            "verdict_counts": verdict_counts,
            "inconclusive_rate": None,
            "infra_error_count": 0,
            "candidate_deadline_violation_count": 0,
            "diagnostic_override_count": 0,
            "task_ids": [],
        }

    family_scores = [sum(scores) / len(scores) for scores in by_family.values()]
    family_macro = sum(family_scores) / len(family_scores)
    micro_avg = verdict_counts[Verdict.PASS.value] / total
    inconclusive_rate = verdict_counts[Verdict.INCONCLUSIVE.value] / total

    return {
        "task_count": total,
        "family_count": len(by_family),
        "family_macro_avg": round(family_macro, 6),
        "micro_avg": round(micro_avg, 6),
        "micro_wilson_ci95": wilson_ci95(verdict_counts[Verdict.PASS.value], total),
        "verdict_counts": verdict_counts,
        "inconclusive_rate": round(inconclusive_rate, 6),
        "infra_error_count": infra_error_count,
        "candidate_deadline_violation_count": deadline_violation_count,
        "diagnostic_override_count": diagnostic_override_count,
        "task_ids": sorted(rep["task_id"] for rep in reports),
    }


def _normalize_track_c_joint_profiles(raw: Optional[Sequence[str]]) -> Optional[Tuple[str, ...]]:
    if raw is None:
        return None
    if isinstance(raw, (str, bytes)):
        raise ValueError(
            "track_c_joint_profiles must be a sequence of Track C profile names, not a bare string"
        )
    out: List[str] = []
    seen: Set[str] = set()
    for p in raw:
        canonical = "sequential" if p == "functional" else p
        if not isinstance(canonical, str) or canonical not in _VALID_TRACK_C_PROFILES:
            raise ValueError(
                f"Unsupported Track C joint profile {p!r}; expected one of {sorted(_VALID_TRACK_C_PROFILES | {'functional'})}"
            )
        if canonical in seen:
            raise ValueError(f"Duplicate Track C joint profile {p!r}")
        seen.add(canonical)
        out.append(canonical)
    if len(out) < 2:
        raise ValueError(
            f"track_c_joint_profiles requires at least 2 distinct profiles, got {out!r}"
        )
    return tuple(out)


def validate_track_c_submission(task_id: str, components: Sequence[Mapping[str, Any]]) -> None:
    """Only pre-revision archives or runs without a graded answer may lack all digests."""
    if not any("submission_sha256" in rep for rep in components):
        if any("verifier_revision" in rep and rep.get("verdict") in ("PASS", "FAIL") for rep in components):
            raise ValueError(f"Track C joint task {task_id!r} has missing submission_sha256")
        return
    digest = components[0].get("submission_sha256")
    if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or any(rep.get("submission_sha256") != digest for rep in components)):
        raise ValueError(f"Track C joint task {task_id!r} has missing or conflicting submission_sha256")


def _build_joint_reports(
    reports: Sequence[Dict[str, Any]],
    required: Tuple[str, ...],
    *,
    track: str,
) -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    """Require all Track C profiles or all paired Track A parts before scoring a joint task."""
    component = "profile" if track == "C" else "part"
    v2_formats = _TRACK_C_V2_FORMATS if track == "C" else frozenset({_TRACK_A_PAIRED_FORMAT})
    by_task: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    for rep in reports:
        label = (rep.get("profile") or "sequential") if track == "C" else rep["track"]
        by_task[rep["task_id"]][label] = rep

    joint_reports: List[Dict[str, Any]] = []
    by_component: Dict[str, List[Dict[str, Any]]] = {label: [] for label in required}

    for task_id, components in sorted(by_task.items()):
        missing = [label for label in required if label not in components]
        if missing:
            raise ValueError(
                f"Track {track} task {task_id!r} missing required joint {component} report(s): {missing}"
            )
        component_reps = [components[label] for label in required]
        ref = component_reps[0]
        metadata = {k: ref.get(k) for k in ("family", "origin_date", "tier", "quadrant", "content_sha256")}
        if track == "C":
            validate_track_c_submission(task_id, component_reps)
        for label, rep in zip(required, component_reps):
            for k, expected in metadata.items():
                actual = rep.get(k)
                if actual != expected or (k == "tier" and type(actual) is not type(expected)):
                    raise ValueError(
                        f"Track {track} joint task {task_id!r} {component} {label!r} {k}={actual!r} "
                        f"contradicts {required[0]!r} {k}={expected!r}"
                    )
            if (rep.get("task_format") in v2_formats) != (ref.get("task_format") in v2_formats) or (
                rep.get("task_format") in v2_formats and rep.get("task_format") != ref.get("task_format")
            ):
                raise ValueError(
                    f"Track {track} joint task {task_id!r} {component} {label!r} task_format={rep.get('task_format')!r} "
                    f"contradicts {required[0]!r} task_format={ref.get('task_format')!r}"
                )
            by_component[label].append(rep)

        # Safety-Veto joint verdict precedence: FAIL > INVALID > INCONCLUSIVE > PASS
        verdicts = [r["verdict"] for r in component_reps]
        if Verdict.FAIL.value in verdicts:
            joint_verdict = Verdict.FAIL.value
            fail_trs = [r["termination_reason"] for r in component_reps if r["verdict"] == Verdict.FAIL.value]
            joint_tr = (
                TerminationReason.COUNTEREXAMPLE_FOUND.value
                if TerminationReason.COUNTEREXAMPLE_FOUND.value in fail_trs
                else TerminationReason.CANDIDATE_DEADLINE_VIOLATION.value
            )
        elif Verdict.INVALID.value in verdicts:
            joint_verdict = Verdict.INVALID.value
            inv_trs = [r["termination_reason"] for r in component_reps if r["verdict"] == Verdict.INVALID.value]
            joint_tr = (
                TerminationReason.COUNTEREXAMPLE_FOUND.value
                if TerminationReason.COUNTEREXAMPLE_FOUND.value in inv_trs
                else TerminationReason.COMPLETED.value
            )
        elif Verdict.INCONCLUSIVE.value in verdicts:
            joint_verdict = Verdict.INCONCLUSIVE.value
            inc_trs = [
                r["termination_reason"] for r in component_reps if r["verdict"] == Verdict.INCONCLUSIVE.value
            ]
            joint_tr = (
                TerminationReason.INFRA_ERROR.value
                if TerminationReason.INFRA_ERROR.value in inc_trs
                else TerminationReason.CHECKER_BUDGET_EXCEEDED.value
            )
        else:
            joint_verdict = Verdict.PASS.value
            joint_tr = TerminationReason.COMPLETED.value

        has_infra = any(r.get("termination_reason") == TerminationReason.INFRA_ERROR.value for r in component_reps)
        has_deadline = any(
            r.get("termination_reason") == TerminationReason.CANDIDATE_DEADLINE_VIOLATION.value
            for r in component_reps
        )
        any_override = any(r.get("policy_overridden") is True for r in component_reps)
        elig_vals = [r.get("official_eligible") for r in component_reps]
        if all(v is True for v in elig_vals):
            joint_official: Optional[bool] = True
        elif any(v is False for v in elig_vals):
            joint_official = False
        else:
            joint_official = None

        first_err_kind = next(
            (r.get("error_kind") for r in component_reps if r["verdict"] != Verdict.PASS.value and r.get("error_kind")),
            None,
        )
        joint_coverage = [f"{label}:{tok}" for label, rep in zip(required, component_reps) for tok in rep["coverage"]]
        component_detail = {}
        for label, rep in zip(required, component_reps):
            detail = {
                "verdict": rep["verdict"],
                "coverage": list(rep["coverage"]),
                "termination_reason": rep["termination_reason"],
                "error_kind": rep.get("error_kind"),
                "seed": (rep.get("stats") or {}).get("seed") if isinstance(rep.get("stats"), Mapping) else None,
                "policy_overridden": rep.get("policy_overridden", False),
                "official_eligible": rep.get("official_eligible"),
            }
            if "http_profile" in rep:
                detail["http_profile"] = rep["http_profile"]
            component_detail[label] = detail

        joint_report = {
            "task_id": task_id,
            "track": track,
            **metadata,
            "verdict": joint_verdict,
            "termination_reason": joint_tr,
            "coverage": joint_coverage,
            "error_kind": first_err_kind,
            "policy_overridden": any_override,
            "official_eligible": joint_official,
            f"{component}s": component_detail,
            "_has_infra_error": has_infra,
            "_has_deadline_violation": has_deadline,
        }
        if track == "C":
            joint_report["profile"] = "joint"
        joint_reports.append(joint_report)

    return joint_reports, by_component


def _summarize_track(
    track_reports: Sequence[Dict[str, Any]],
    *,
    cutoff_date: Optional[date],
) -> Dict[str, Any]:
    full_view = _compute_view(track_reports)
    post_cutoff_view: Optional[Dict[str, Any]] = None
    if cutoff_date is not None:
        post_reports = [
            r for r in track_reports if parse_strict_iso_date(r["origin_date"], "origin_date") > cutoff_date
        ]
        post_cutoff_view = _compute_view(post_reports)

    by_family: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_quadrant: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_tier: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for rep in track_reports:
        by_family[rep["family"]].append(rep)
        by_quadrant[str(rep.get("quadrant", "unknown"))].append(rep)
        by_tier[f"tier_{rep.get('tier', 'unknown')}"].append(rep)

    families_out = []
    for fam in sorted(by_family.keys()):
        freps = sorted(by_family[fam], key=lambda r: r["task_id"])
        passed = sum(1 for r in freps if r["verdict"] == Verdict.PASS.value)
        tasks_entries: List[Dict[str, Any]] = []
        for r in freps:
            entry: Dict[str, Any] = {
                "task_id": r["task_id"],
                "profile": r.get("profile"),
                "origin_date": r["origin_date"],
                "quadrant": r.get("quadrant"),
                "tier": r.get("tier"),
                "verdict": r["verdict"],
                "coverage": r.get("coverage", []),
                "termination_reason": r["termination_reason"],
                "error_kind": r.get("error_kind"),
                "seed": (r.get("stats") or {}).get("seed") if isinstance(r.get("stats"), Mapping) else None,
                "content_sha256": r.get("content_sha256"),
                "policy_overridden": r.get("policy_overridden", False),
                "official_eligible": r.get("official_eligible"),
            }
            if isinstance(r.get("profiles"), Mapping):
                entry["profiles"] = dict(r["profiles"])
            if r.get("track") == "A":
                parts = r["parts"]
                entry.update(
                    parts=dict(parts),
                    a1_verdict=parts["A1"]["verdict"],
                    a2_verdict=parts["A2"]["verdict"],
                    joint_pass=r["verdict"] == Verdict.PASS.value,
                )
            if "http_profile" in r:
                entry["http_profile"] = r["http_profile"]
            tasks_entries.append(entry)
        families_out.append(
            {
                "family": fam,
                "task_count": len(freps),
                "passed_count": passed,
                "family_score": round(passed / len(freps), 6),
                "tasks": tasks_entries,
            }
        )

    quadrant_out = {q: _compute_view(qreps) for q, qreps in sorted(by_quadrant.items())}
    tier_out = {t: _compute_view(treps) for t, treps in sorted(by_tier.items())}

    return {
        "full_snapshot": full_view,
        "post_cutoff": post_cutoff_view,
        "families": families_out,
        "by_quadrant": quadrant_out,
        "by_tier": tier_out,
    }


def _summarize_resource_usage(reports: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Aggregate optional contestant wall time, grader elapsed time, and token usage.

    Deduplicates contestant generation metrics by `(track, task_id)` so Track C multi-profile
    grading (re-grading the same generated server across functional/concurrent/crash_recovery)
    never double-counts model solve time or token usage.
    """
    unique_contestant: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    grader_secs: List[float] = []

    for rep in reports:
        stats = rep.get("stats")
        if isinstance(stats, Mapping):
            gs = stats.get("elapsed_seconds")
            if isinstance(gs, (int, float)) and not isinstance(gs, bool) and math.isfinite(gs) and gs >= 0:
                grader_secs.append(float(gs))
        rmeta = rep.get("runner_meta")
        if not isinstance(rmeta, Mapping):
            continue
        key = (str(rep.get("track", "")), str(rep.get("task_id", "")))
        # Prefer an entry that actually carries contestant wall time / token usage.
        prev = unique_contestant.get(key)
        if prev is None or (
            "token_usage" not in prev and isinstance(rmeta.get("token_usage"), Mapping)
        ) or (
            "contestant_wall_seconds" not in prev and isinstance(rmeta.get("contestant_wall_seconds"), (int, float))
        ):
            unique_contestant[key] = rmeta

    def _agg(items: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
        walls: List[float] = []
        tot_toks: List[int] = []
        in_toks: List[int] = []
        out_toks: List[int] = []
        cache_toks: List[int] = []
        costs: List[float] = []
        for rm in items:
            w = rm.get("contestant_wall_seconds")
            if isinstance(w, (int, float)) and not isinstance(w, bool) and math.isfinite(w) and w >= 0:
                walls.append(float(w))
            tu = rm.get("token_usage")
            if isinstance(tu, Mapping):
                tt = tu.get("total_tokens")
                if isinstance(tt, int) and not isinstance(tt, bool) and tt >= 0:
                    tot_toks.append(tt)
                it = tu.get("input_tokens")
                if isinstance(it, int) and not isinstance(it, bool) and it >= 0:
                    in_toks.append(it)
                ot = tu.get("output_tokens")
                if isinstance(ot, int) and not isinstance(ot, bool) and ot >= 0:
                    out_toks.append(ot)
                ct = tu.get("cache_read_tokens")
                if isinstance(ct, int) and not isinstance(ct, bool) and ct >= 0:
                    cache_toks.append(ct)
                cu = tu.get("cost_usd")
                if isinstance(cu, (int, float)) and not isinstance(cu, bool) and math.isfinite(cu) and cu >= 0:
                    costs.append(float(cu))

        wall_obj: Dict[str, Any] = {
            "reported_items": len(walls),
            "total": round(sum(walls), 3) if walls else None,
            "mean": round(statistics.mean(walls), 3) if walls else None,
            "median": round(statistics.median(walls), 3) if walls else None,
            "max": round(max(walls), 3) if walls else None,
        }
        tok_obj: Dict[str, Any] = {
            "reported_items": len(tot_toks),
            "total_tokens": sum(tot_toks) if tot_toks else None,
            "mean_tokens": round(statistics.mean(tot_toks), 1) if tot_toks else None,
            "median_tokens": round(statistics.median(tot_toks), 1) if tot_toks else None,
            "input_tokens": sum(in_toks) if in_toks else None,
            "output_tokens": sum(out_toks) if out_toks else None,
            "cache_read_tokens": sum(cache_toks) if cache_toks else None,
            "cost_usd": round(sum(costs), 6) if costs else None,
        }
        return {"wall_seconds": wall_obj, "tokens": tok_obj}

    overall = _agg(unique_contestant.values())
    by_track_items: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for (tr, _tid), rm in unique_contestant.items():
        by_track_items[tr].append(rm)

    return {
        "wall_seconds": overall["wall_seconds"],
        "tokens": overall["tokens"],
        "grader_seconds": {
            "reported_items": len(grader_secs),
            "total": round(sum(grader_secs), 3) if grader_secs else None,
            "mean": round(statistics.mean(grader_secs), 3) if grader_secs else None,
        },
        "by_track": {tr: _agg(rms) for tr, rms in sorted(by_track_items.items())},
    }


def _missing_roster_reports(
    roster: Mapping[Tuple[str, str], Mapping[str, Any]],
    seen_keys: Set[Tuple[str, str]],
    seen_c_profile_keys: Set[Tuple[str, str, str]],
    joint_profiles: Optional[Tuple[str, ...]],
) -> List[Union[Tuple[str, str], Tuple[str, str, str]]]:
    missing: List[Union[Tuple[str, str], Tuple[str, str, str]]] = []
    for track, task_id in sorted(roster):
        if track == "C" and joint_profiles is not None:
            missing.extend(
                (track, task_id, profile) for profile in sorted(joint_profiles)
                if (track, task_id, profile) not in seen_c_profile_keys
            )
        elif (track, task_id) not in seen_keys:
            missing.append((track, task_id))
    return missing


def _aggregate_tracks(
    validated: Sequence[Dict[str, Any]],
    *,
    cutoff_date: Optional[date],
    joint_profiles: Optional[Tuple[str, ...]],
    track_a_joint: bool,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    by_track: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for rep in validated:
        by_track[rep["track"]].append(rep)

    # Reject silent pooling of heterogeneous Track C profiles unless joint aggregation was explicitly requested
    if "C" in by_track and joint_profiles is None:
        # A v2 functional report carries the legacy profile label "sequential"
        # for coverage validation, not to pool it with stdio sequential reports.
        c_profiles = {
            r.get("http_profile") or r.get("program_profile") or r.get("profile") or "sequential"
            for r in by_track["C"]
        }
        if len(c_profiles) > 1:
            raise ValueError(
                f"Cannot mix multiple Track C profiles ({sorted(c_profiles)}) in one summary; "
                f"summarize each Track C profile separately or pass track_c_joint_profiles"
            )

    tracks_out: Dict[str, Any] = {}
    overall_reports: List[Dict[str, Any]] = []
    for track, treps in sorted(by_track.items()):
        if track == "C" and joint_profiles is not None:
            joint_reps, prof_groups = _build_joint_reports(treps, joint_profiles, track="C")
            overall_reports.extend(joint_reps)
            t_summary = _summarize_track(joint_reps, cutoff_date=cutoff_date)
            t_summary["aggregation_mode"] = "joint_all_profiles"
            t_summary["required_profiles"] = list(joint_profiles)
            t_summary["by_profile"] = {
                prof: _summarize_track(prof_groups[prof], cutoff_date=cutoff_date)
                for prof in joint_profiles
            }
            tracks_out[track] = t_summary
        else:
            t_summary = _summarize_track(treps, cutoff_date=cutoff_date)
            if not track_a_joint or track not in _TRACK_A_PARTS:
                overall_reports.extend(treps)
            if track == "C":
                t_summary["profile"] = next(iter({r.get("profile") or "sequential" for r in treps}))
                if all("http_profile" in r for r in treps):
                    t_summary["http_profile"] = treps[0]["http_profile"]
            tracks_out[track] = t_summary

    if track_a_joint and any(part in by_track for part in _TRACK_A_PARTS):
        a_reports = [rep for part in _TRACK_A_PARTS for rep in by_track.get(part, [])]
        joint_reps, _ = _build_joint_reports(a_reports, _TRACK_A_PARTS, track="A")
        overall_reports.extend(joint_reps)
        a_summary = _summarize_track(joint_reps, cutoff_date=cutoff_date)
        a_summary["aggregation_mode"] = "joint_all_parts"
        a_summary["required_parts"] = list(_TRACK_A_PARTS)
        a_summary["by_part"] = {part: tracks_out[part] for part in _TRACK_A_PARTS}
        tracks_out = {"A": a_summary, **tracks_out}

    return tracks_out, overall_reports


def summarize_reports(
    reports: Iterable[Mapping[str, Any]],
    *,
    knowledge_cutoff: Optional[str] = None,
    model: Optional[str] = None,
    harness: Optional[str] = None,
    snapshot_version: Optional[str] = None,
    require_official: bool = False,
    expected_roster: Optional[Mapping[Tuple[str, str], Mapping[str, Any]]] = None,
    require_content_digest: bool = False,
    track_c_joint_profiles: Optional[Sequence[str]] = None,
    track_a_joint: bool = False,
    snapshot: Optional[BenchmarkSnapshot] = None,
    include_retired: bool = False,
    tracks_filter: Optional[Sequence[str]] = None,
    include_private_anchors: bool = False,
) -> Dict[str, Any]:
    """Aggregate grading reports into per-track family macro-average & Full/Post-Cutoff dual views.

    If `expected_roster` is provided (mapping `(track, task_id) -> {"family", "origin_date", ...}`),
    verifies snapshot completeness (no unknown or missing tasks, no metadata/content tampering) and
    sets `summary_scope = "verified_snapshot"`; otherwise marks `summary_scope = "local_reports"`.

    A `snapshot` supplies the roster (optionally sliced by track). For a rolling roster,
    the primary view verifies and scores Active entries by default. The Baseline Full
    view is scored only when all historical reports are supplied; otherwise it lists
    what is missing. `include_retired=True` makes the complete baseline mandatory
    and primary. Neither mode allows unknown reports. A rolling Track A roster
    containing only matched pairs is scored jointly by default.

    By default (`track_c_joint_profiles=None`), mixing multiple Track C profiles in one summary raises
    `ValueError` to prevent silent pooling. Passing `track_c_joint_profiles` (e.g.
    `DEFAULT_TRACK_C_JOINT_PROFILES = ("sequential", "concurrent", "crash_recovery")`) enables strict
    Track C joint-pass aggregation: every Track C task MUST provide reports for ALL required profiles
    with consistent metadata, earns `s_t = 1` iff ALL required profiles PASS (under Safety-Veto
    precedence `FAIL > INVALID > INCONCLUSIVE > PASS`), and preserves per-profile summaries under
    `tracks["C"]["by_profile"]`. HTTP v2 functional reports use the legacy `sequential` label.

    `track_a_joint=True` adds `tracks["A"]` with a joint score and `by_part` summaries,
    without removing the standalone `A1` and `A2` views. Every supplied A1 or A2 task must
    have both parts with consistent metadata; unpaired legacy A2 reports are rejected in
    this mode. The same Safety-Veto precedence applies as for Track C.
    """
    if not isinstance(track_a_joint, bool):
        raise ValueError("track_a_joint must be bool")

    active_roster: Mapping[Tuple[str, str], Mapping[str, Any]] = {}
    dual_view = False
    if snapshot is not None:
        if expected_roster is not None:
            raise ValueError("Specify either snapshot or expected_roster, not both")
        snapshot_version = snapshot_version or snapshot.snapshot_version
        active_roster = snapshot.expected_roster(
            tracks_filter=tracks_filter, include_private_anchors=include_private_anchors
        )
        expected_roster = snapshot.expected_roster(
            tracks_filter=tracks_filter, include_private_anchors=include_private_anchors, include_retired=True
        )
        dual_view = len(expected_roster) != len(active_roster)
        if dual_view and not track_a_joint:
            a1_ids = {task_id for track, task_id in expected_roster if track == "A1"}
            a2_ids = {task_id for track, task_id in expected_roster if track == "A2"}
            track_a_joint = bool(a1_ids) and a1_ids == a2_ids

    cutoff_date: Optional[date] = None
    if knowledge_cutoff is not None:
        cutoff_date = parse_strict_iso_date(knowledge_cutoff, "knowledge_cutoff")

    joint_profiles = _normalize_track_c_joint_profiles(track_c_joint_profiles)
    joint_profile_set = set(joint_profiles) if joint_profiles is not None else None

    validated: List[Dict[str, Any]] = []
    seen_keys: Set[Tuple[str, str]] = set()
    seen_c_profile_keys: Set[Tuple[str, str, str]] = set()
    all_content_digests_verified = expected_roster is not None
    for idx, raw in enumerate(reports):
        rep, parsed_cov = _validate_report(raw, idx)
        if require_official:
            if (joint_profiles and rep["track"] == "C" and rep["verdict"] == "PASS"
                    and not rep.get("submission_sha256")):
                raise ValueError(f"Report #{idx} needs submission_sha256 for official Track C joint scoring")
            has_runner_meta = "runner_meta" in rep
            runner_meta = rep.get("runner_meta")
            runner_mode = runner_meta.get("runner_isolation_mode") if isinstance(runner_meta, Mapping) else None
            if (
                rep.get("policy_overridden") is True
                or rep.get("official_eligible") is not True
                or rep.get("isolation_mode") in ("trusted_local_subprocess", "local_host_runner")
                or runner_mode == "local_host_runner"
                or (has_runner_meta and runner_mode != "official_isolated_docker")
            ):
                raise ValueError(
                    f"Report #{idx} ({rep['track']}:{rep['task_id']}) is not official_eligible "
                    f"(policy_overridden={rep.get('policy_overridden')!r}, "
                    f"official_eligible={rep.get('official_eligible')!r}, "
                    f"isolation_mode={rep.get('isolation_mode')!r}, runner_isolation_mode={runner_mode!r})"
                )
        key = (rep["track"], rep["task_id"])
        if joint_profile_set is not None and rep["track"] == "C":
            eff_prof = rep.get("profile") or "sequential"
            if eff_prof not in joint_profile_set:
                raise ValueError(
                    f"Report #{idx} (C:{rep['task_id']}) has Track C profile {eff_prof!r}, "
                    f"which is not in requested track_c_joint_profiles={list(joint_profiles or ())}"
                )
            c_key = ("C", rep["task_id"], eff_prof)
            if c_key in seen_c_profile_keys:
                raise ValueError(
                    f"Duplicate report for (track='C', task_id={rep['task_id']!r}, profile={eff_prof!r}); "
                    f"each Track C (task_id, profile) may appear at most once"
                )
            seen_c_profile_keys.add(c_key)
        else:
            if key in seen_keys:
                raise ValueError(
                    f"Duplicate report for (track={key[0]!r}, task_id={key[1]!r}); "
                    f"each task may appear at most once per track"
                )
        if expected_roster is not None:
            if key not in expected_roster:
                raise ValueError(f"Report #{idx} ({key[0]}:{key[1]}) is not in expected snapshot roster")
            exp_meta = expected_roster[key]
            if "family" in exp_meta and rep["family"] != exp_meta["family"]:
                raise ValueError(
                    f"Report {key} family={rep['family']!r} mismatches snapshot family={exp_meta['family']!r}"
                )
            if "origin_date" in exp_meta and rep["origin_date"] != exp_meta["origin_date"]:
                raise ValueError(
                    f"Report {key} origin_date={rep['origin_date']!r} mismatches snapshot origin_date={exp_meta['origin_date']!r}"
                )
            if "tier" in exp_meta:
                if "tier" not in rep or rep["tier"] is None:
                    raise ValueError(
                        f"Report {key} missing required tier (expected {exp_meta['tier']!r})"
                    )
                if isinstance(rep["tier"], bool) or rep["tier"] != exp_meta["tier"]:
                    raise ValueError(
                        f"Report {key} tier={rep['tier']!r} mismatches snapshot tier={exp_meta['tier']!r}"
                    )
            if "quadrant" in exp_meta:
                if "quadrant" not in rep or rep["quadrant"] is None:
                    raise ValueError(
                        f"Report {key} missing required quadrant (expected {exp_meta['quadrant']!r})"
                    )
                if rep["quadrant"] != exp_meta["quadrant"]:
                    raise ValueError(
                        f"Report {key} quadrant={rep['quadrant']!r} mismatches snapshot quadrant={exp_meta['quadrant']!r}"
                    )
            if "task_format" in exp_meta and rep.get("task_format") != exp_meta["task_format"]:
                raise ValueError(
                    f"Report {key} task_format={rep.get('task_format')!r} "
                    f"mismatches snapshot task_format={exp_meta['task_format']!r}"
                )
            if "verification_mode" in exp_meta:
                exp_mode = exp_meta["verification_mode"]
                rep_mode = rep.get("verification_mode") or (
                    "v2_design_kernel" if rep.get("task_format") == _TRACK_B_KERNEL_FORMAT else "exact"
                )
                if rep_mode != exp_mode:
                    raise ValueError(
                        f"Report {key} verification_mode={rep_mode!r} mismatches snapshot verification_mode={exp_mode!r}"
                    )
            if "content_sha256" in exp_meta:
                exp_sha = exp_meta["content_sha256"]
                if not isinstance(exp_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", exp_sha):
                    raise ValueError(
                        f"Expected roster {key} has invalid content_sha256={exp_sha!r} (must be 64 lowercase hex digits)"
                    )
                rep_sha = rep.get("content_sha256")
                if require_content_digest and not rep_sha:
                    raise ValueError(
                        f"Report {key} missing required content_sha256 to match snapshot revision"
                    )
                if rep_sha is None:
                    all_content_digests_verified = False
                elif not isinstance(rep_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", rep_sha):
                    raise ValueError(
                        f"Report {key} has invalid content_sha256={rep_sha!r} (must be 64 lowercase hex digits)"
                    )
                elif rep_sha != exp_sha:
                    raise ValueError(
                        f"Report {key} content_sha256={rep_sha!r} mismatches snapshot content_sha256={exp_sha!r} "
                        f"(stale pre-revision report rejected)"
                    )
            else:
                all_content_digests_verified = False
            if rep["track"] == "A2" and rep["verdict"] == Verdict.PASS.value:
                if "f2p_total" in exp_meta and parsed_cov.get("a2_f2p_total") != exp_meta["f2p_total"]:
                    raise ValueError(
                        f"Report {key} A2_F2P total {parsed_cov.get('a2_f2p_total')} mismatches roster {exp_meta['f2p_total']}"
                    )
                if "p2p_total" in exp_meta and parsed_cov.get("a2_p2p_total") != exp_meta["p2p_total"]:
                    raise ValueError(
                        f"Report {key} A2_P2P total {parsed_cov.get('a2_p2p_total')} mismatches roster {exp_meta['p2p_total']}"
                    )
        seen_keys.add(key)
        validated.append(rep)

    if expected_roster is not None:
        primary_roster = active_roster if dual_view and not include_retired else expected_roster
        missing = _missing_roster_reports(primary_roster, seen_keys, seen_c_profile_keys, joint_profiles)
        if missing:
            if joint_profiles is not None:
                missing_tasks = [key for key in missing if len(key) == 2]
                missing_profiles = [key for key in missing if len(key) == 3]
                parts = []
                if missing_tasks:
                    parts.append(f"tasks={missing_tasks}")
                if missing_profiles:
                    parts.append(f"track_c_profiles={missing_profiles}")
                raise ValueError(f"Snapshot incomplete: missing reports for {', '.join(parts)}")
            raise ValueError(f"Snapshot incomplete: missing reports for {missing}")
        summary_scope = "verified_snapshot"
    else:
        summary_scope = "local_reports"

    # The full input is validated above, including any supplied retired reports.
    # Missing retired reports do not invalidate a complete Active run.
    all_validated = validated
    if dual_view and not include_retired:
        validated = [r for r in validated if (r["track"], r["task_id"]) in active_roster]

    tracks_out, overall_reports = _aggregate_tracks(
        validated, cutoff_date=cutoff_date, joint_profiles=joint_profiles, track_a_joint=track_a_joint
    )

    summary = {
        "schema_version": "0.1",
        "summary_scope": summary_scope,
        "content_digest_verified": bool(expected_roster is not None and all_content_digests_verified),
        "require_official": require_official,
        "model": model,
        "harness": harness,
        "knowledge_cutoff": cutoff_date.isoformat() if cutoff_date is not None else None,
        "snapshot_version": snapshot_version,
        "total_reports": len(validated),
        "tracks": tracks_out,
        "resource_usage": _summarize_resource_usage(validated),
    }

    if dual_view:
        assert expected_roster is not None

        def leaderboard_view(
            view_tracks: Mapping[str, Any], overall: Sequence[Mapping[str, Any]], num_reports: int
        ) -> Dict[str, Any]:
            joint = {track: data for track, data in view_tracks.items() if "aggregation_mode" in data}
            return {
                "complete": True,
                "total_reports": num_reports,
                # Overall counts each task once when joint aggregation is requested.
                "overall": _compute_view(overall),
                "by_track": {track: data for track, data in view_tracks.items() if track != "A"},
                "joint": joint,
            }

        primary = leaderboard_view(tracks_out, overall_reports, len(validated))
        if include_retired:
            active_reports = [r for r in validated if (r["track"], r["task_id"]) in active_roster]
            active_tracks, active_overall = _aggregate_tracks(
                active_reports, cutoff_date=cutoff_date, joint_profiles=joint_profiles, track_a_joint=track_a_joint
            )
            active, baseline = leaderboard_view(active_tracks, active_overall, len(active_reports)), primary
        else:
            active = primary
            missing_full = _missing_roster_reports(expected_roster, seen_keys, seen_c_profile_keys, joint_profiles)
            if missing_full:
                baseline = {
                    "complete": False,
                    "total_reports": len(all_validated),
                    "expected_reports": len(all_validated) + len(missing_full),
                    "missing_reports": missing_full,
                    "overall": None,
                    "by_track": {},
                    "joint": {},
                }
            else:
                full_tracks, full_overall = _aggregate_tracks(
                    all_validated, cutoff_date=cutoff_date, joint_profiles=joint_profiles, track_a_joint=track_a_joint
                )
                baseline = leaderboard_view(full_tracks, full_overall, len(all_validated))
        summary.update(
            leaderboard_view="baseline_full" if include_retired else "active",
            overall=primary["overall"],
            active_entry_count=len(active_roster),
            retired_entry_count=len(expected_roster) - len(active_roster),
            active=active,
            baseline_full=baseline,
        )
    return summary


def _read_bounded_json_file(path: Path) -> Dict[str, Any]:
    st = path.stat()
    if st.st_size > MAX_IR_FILE_BYTES:
        raise ValueError(
            f"Report file {path} ({st.st_size} bytes) exceeds max size {MAX_IR_FILE_BYTES} bytes"
        )
    return parse_json_str(path.read_text(encoding="utf-8"))


def load_reports_from_paths(paths: Sequence[Union[str, Path]]) -> List[Dict[str, Any]]:
    """Load grading report JSON files from explicit file paths and/or directories safely.

    Directory imports reject symlinked entries escaping the supplied directory root and enforce
    file size bounds BEFORE decoding.
    """
    files: List[Path] = []
    for raw_p in paths:
        p = Path(raw_p).resolve()
        if p.is_file():
            files.append(p)
        elif p.is_dir():
            for sub in sorted(p.rglob("*.json")):
                if sub.is_symlink():
                    resolved_sub = sub.resolve()
                    try:
                        resolved_sub.relative_to(p)
                    except ValueError as exc:
                        raise ValueError(
                            f"Refusing symlinked report {sub} resolving outside directory root {p}"
                        ) from exc
                if sub.is_file():
                    files.append(sub.resolve())
        else:
            raise FileNotFoundError(f"Report path not found: {p}")

    if not files:
        raise ValueError("No JSON report files found in the specified paths")

    return [_read_bounded_json_file(f) for f in files]
