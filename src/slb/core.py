"""Shared core types and strict JSON loader for StateLogic-Bench.

Replaces the legacy EFSM IR / verifier dependency for modern v2/v3 tracks:
- Strict 3-field verdict semantics (`Verdict`, `TerminationReason`, `VerificationReport`)
- Strict JSON parser rejecting duplicate keys, NaN/Infinity, lone UTF-16 surrogates,
  and oversized payloads (`parse_json_str`, `IRValidationError`, `MAX_IR_FILE_BYTES`).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

MAX_IR_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap on JSON documents


class IRValidationError(Exception):
    """Raised when a structured JSON payload violates syntax, size, or schema rules."""

    def __init__(self, message: str, error_kind: str = "SCHEMA_ERROR") -> None:
        super().__init__(message)
        self.error_kind = error_kind


class Verdict(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    INVALID = "INVALID"
    INCONCLUSIVE = "INCONCLUSIVE"


class TerminationReason(str, Enum):
    COMPLETED = "COMPLETED"
    COUNTEREXAMPLE_FOUND = "COUNTEREXAMPLE_FOUND"
    CHECKER_BUDGET_EXCEEDED = "CHECKER_BUDGET_EXCEEDED"
    CANDIDATE_DEADLINE_VIOLATION = "CANDIDATE_DEADLINE_VIOLATION"
    INFRA_ERROR = "INFRA_ERROR"


@dataclass(frozen=True)
class LintReport:
    structurally_unreachable_states: Tuple[str, ...] = ()
    unreachable_states: Optional[Tuple[str, ...]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "structurally_unreachable_states": list(self.structurally_unreachable_states),
            "unreachable_states": (
                list(self.unreachable_states) if self.unreachable_states is not None else None
            ),
        }


@dataclass(frozen=True)
class VerificationStats:
    states_visited: int = 0
    transitions_checked: int = 0
    completed_depth: int = 0
    alphabet_size: int = 0
    elapsed_seconds: float = 0.0
    include_time: bool = True
    include_same_tick_event: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "states_visited": self.states_visited,
            "transitions_checked": self.transitions_checked,
            "completed_depth": self.completed_depth,
            "alphabet_size": self.alphabet_size,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            "explored_domain": {
                "include_time": self.include_time,
                "include_same_tick_event": self.include_same_tick_event,
            },
        }


@dataclass(frozen=True)
class VerificationReport:
    verdict: Verdict
    coverage: Tuple[str, ...]
    termination_reason: TerminationReason
    error_kind: Optional[str] = None
    error_message: Optional[str] = None
    counterexample: Optional[Any] = None
    lint: LintReport = field(default_factory=LintReport)
    stats: VerificationStats = field(default_factory=VerificationStats)

    @property
    def score(self) -> int:
        return 1 if self.verdict == Verdict.PASS else 0

    def to_dict(self) -> Dict[str, Any]:
        ce = (
            self.counterexample.to_dict()
            if hasattr(self.counterexample, "to_dict")
            else self.counterexample
        )
        return {
            "verdict": self.verdict.value,
            "score": self.score,
            "coverage": list(self.coverage),
            "termination_reason": self.termination_reason.value,
            "error_kind": self.error_kind,
            "error_message": self.error_message,
            "lint": self.lint.to_dict(),
            "stats": self.stats.to_dict(),
            "counterexample": ce,
        }


def _no_dup_object_pairs_hook(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise IRValidationError(f"Duplicate JSON key: {k!r}", error_kind="SYNTAX_ERROR")
        out[k] = v
    return out


def _reject_json_constant(token: str) -> Any:
    raise IRValidationError(f"Forbidden JSON constant: {token!r}", error_kind="SYNTAX_ERROR")


def _parse_finite_json_float(token: str) -> float:
    val = float(token)
    if not math.isfinite(val):
        raise IRValidationError(
            f"Non-finite JSON floating-point value: {token!r}", error_kind="SYNTAX_ERROR"
        )
    return val


def _assert_no_lone_surrogates(obj: Any) -> None:
    if isinstance(obj, str):
        if obj.isascii():
            return
        try:
            obj.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise IRValidationError(
                "Unpaired UTF-16 surrogate code point is forbidden in JSON string",
                error_kind="SYNTAX_ERROR",
            ) from None
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_lone_surrogates(item)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_lone_surrogates(k)
            _assert_no_lone_surrogates(v)


def parse_json_str(text: str) -> Dict[str, Any]:
    """Parse a JSON object strictly without duplicate keys, NaN/Inf, or lone surrogates."""
    if len(text.encode("utf-8", errors="replace")) > MAX_IR_FILE_BYTES:
        raise IRValidationError(
            f"JSON document exceeds maximum {MAX_IR_FILE_BYTES} bytes", error_kind="SYNTAX_ERROR"
        )
    try:
        data = json.loads(
            text,
            object_pairs_hook=_no_dup_object_pairs_hook,
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_json_float,
        )
        _assert_no_lone_surrogates(data)
    except IRValidationError:
        raise
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise IRValidationError(f"Invalid JSON: {exc}", error_kind="SYNTAX_ERROR") from exc
    if not isinstance(data, dict):
        raise IRValidationError(f"Top-level JSON document must be an object, got {type(data).__name__}")
    return data
