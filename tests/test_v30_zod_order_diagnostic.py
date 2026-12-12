"""Offline Zod A2 diagnostic: top-level issue order vs. diagnostic content."""

import subprocess
from pathlib import Path
from xml.etree import ElementTree

from slb.snapshot import compute_task_content_sha256
from slb.v2.track_a_paired import _materialize, load_paired_a_task


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_0/a30_oss_zod_union_shared_issue_coalesce"
HIDDEN = "slb-tests/zod-union-shared-issue.test.ts"
THREE_WAY = "three_way_union_retains_exact_option_residuals"
ORDER_FAILURES = {
    THREE_WAY,
    "recursive_union_reports_one_choice_per_failing_level",
    "async_xor_coalesces_only_when_no_option_matches",
    "wide_options_keep_ambiguous_field_paths_distinct",
}


def _check_suite(workspace, a2, expected_failures, reason=None):
    result = subprocess.run(
        [*a2.test_command, "--test-reporter=junit", HIDDEN],
        cwd=workspace, capture_output=True, text=True, timeout=a2.budget.test_deadline_seconds,
    )
    assert result.returncode == (1 if expected_failures else 0), (result.stdout, result.stderr)
    rows = ElementTree.fromstring(result.stdout).findall(".//testcase")
    selectors = [f"{HIDDEN}::{row.attrib['name']}" for row in rows]
    assert len(set(selectors)) == 13
    assert sorted(selectors) == sorted(a2.f2p_tests + a2.p2p_tests)
    failures = {}
    for row in rows:
        assert row.find("skipped") is None and row.find("error") is None
        failure = row.find("failure")
        if failure is not None:
            failures[row.attrib["name"]] = ElementTree.tostring(failure, encoding="unicode")
    assert failures.keys() == expected_failures, failures
    for name, detail in failures.items():
        assert "AssertionError" in detail and reason in detail, (name, detail)


def test_zod_a2_rejects_shared_first_but_multiset_still_checks_paths(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import verify_zod_candidate as diagnostic

    candidate = diagnostic.build_candidate(tmp_path)
    assert compute_task_content_sha256(TASK) == diagnostic.FROZEN
    assert compute_task_content_sha256(candidate) != diagnostic.FROZEN
    original = load_paired_a_task(TASK)
    revised = load_paired_a_task(candidate)
    workspace = tmp_path / "workspace"
    _materialize(original, workspace)
    production = tmp_path / "shared-first.patch"
    production.write_text(diagnostic.shared_first_patch(), encoding="utf-8")

    def apply(patch):
        subprocess.run(["git", "apply", "--no-index", patch], cwd=workspace, check=True, timeout=10)

    apply(production)
    apply(original.a2.test_patch_path)
    _check_suite(workspace, original.a2, ORDER_FAILURES, "Expected values to be strictly deep-equal")

    hidden = workspace / HIDDEN
    hidden.unlink()
    apply(revised.a2.test_patch_path)
    _check_suite(workspace, revised.a2, set())
    source = hidden.read_text(encoding="utf-8")

    def check_change(before, after, failures, reason=None):
        assert source.count(before) == 1
        hidden.write_text(source.replace(before, after), encoding="utf-8")
        _check_suite(workspace, revised.a2, failures, reason)

    # Both named arrays and direct failure(safeParse(...)) expressions are unordered.
    check_change("at(['city'], z.string(), 12), at(['weight'], z.number(), 'heavy')",
                 "at(['weight'], z.number(), 'heavy'), at(['city'], z.string(), 12)", set())
    check_change("['jobs', 0, 'id']", "['jobs', 1, 'id']", {THREE_WAY}, 'missing issue at ["jobs",1,"id"]')
    check_change("[fast, at(['token'], z.string(), true)]", "[at(['token'], z.string(), true), fast]",
                 {THREE_WAY}, 'missing issue at ["jobs",0]')
    # Same length; the expected ID occurs twice but there is only one to consume.
    check_change("at(['jobs', 0, 'limit'], z.int(), null)", "at(['jobs', 0, 'id'], z.string(), false)",
                 {THREE_WAY}, 'missing issue at ["jobs",0,"id"]')
