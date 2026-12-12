"""Tests for family macro-average and strict Post-Cutoff scoring."""

from __future__ import annotations

import pytest

from slb.scoring import summarize_reports


def test_scoring_family_macro_average_and_post_cutoff_boundary():
    """Verify:
    1. Family macro-average weights families equally (NOT raw task count micro-average).
    2. Post-Cutoff uses strict `origin_date > knowledge_cutoff` (equal date excluded).
    3. Empty post-cutoff returns None averages.
    4. INCONCLUSIVE rate and CANDIDATE_DEADLINE_VIOLATION counts are reported explicitly.
    5. Duplicate (track, task_id) reports are rejected.
    """
    reports = [
        {
            "task_id": "famA_t1",
            "track": "C",
            "origin_date": "2026-06-01",  # == cutoff -> excluded from post_cutoff
            "family": "famA",
            "tier": 1,
            "quadrant": "client_interaction",
            "verdict": "PASS",
            "termination_reason": "COMPLETED",
            "coverage": ["SAMPLED(30)"],
        },
        {
            "task_id": "famA_t2",
            "track": "C",
            "origin_date": "2026-09-01",  # > cutoff -> included in post_cutoff
            "family": "famA",
            "tier": 2,
            "quadrant": "client_interaction",
            "verdict": "FAIL",
            "termination_reason": "CANDIDATE_DEADLINE_VIOLATION",
            "coverage": ["SAMPLED(2)"],
        },
        {
            "task_id": "famB_t1",
            "track": "C",
            "origin_date": "2026-10-15",
            "family": "famB",
            "tier": 2,
            "quadrant": "system_tools_lang",
            "verdict": "PASS",
            "termination_reason": "COMPLETED",
            "coverage": ["SAMPLED(30)"],
        },
        {
            "task_id": "famC_t1",
            "track": "C",
            "origin_date": "2026-11-01",
            "family": "famC",
            "tier": 3,
            "quadrant": "distributed_physical_control",
            "verdict": "INCONCLUSIVE",
            "termination_reason": "CHECKER_BUDGET_EXCEEDED",
            "coverage": ["SAMPLED(10)"],
        },
    ]

    summary = summarize_reports(reports, knowledge_cutoff="2026-06-01")
    tc = summary["tracks"]["C"]

    assert tc["full_snapshot"]["task_count"] == 4
    assert tc["full_snapshot"]["family_count"] == 3
    assert tc["full_snapshot"]["micro_avg"] == 0.5
    assert tc["full_snapshot"]["family_macro_avg"] == 0.5
    assert tc["full_snapshot"]["inconclusive_rate"] == 0.25
    assert tc["full_snapshot"]["candidate_deadline_violation_count"] == 1

    assert tc["post_cutoff"]["task_count"] == 3
    assert tc["post_cutoff"]["family_count"] == 3
    assert tc["post_cutoff"]["task_ids"] == ["famA_t2", "famB_t1", "famC_t1"]
    assert tc["post_cutoff"]["family_macro_avg"] == round(1 / 3, 6)
    assert tc["post_cutoff"]["inconclusive_rate"] == round(1 / 3, 6)

    empty_post = summarize_reports(reports, knowledge_cutoff="2026-12-31")["tracks"]["C"]["post_cutoff"]
    assert empty_post["task_count"] == 0
    assert empty_post["family_macro_avg"] is None
    assert empty_post["micro_avg"] is None
    assert empty_post["inconclusive_rate"] is None

    with pytest.raises(ValueError, match="Duplicate report"):
        summarize_reports([reports[0], reports[0]])
