"""Real ratatui-core frame output, independent reproduction, and partial repairs."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from slb.sandbox import SandboxConfig
from slb.v2.track_a_paired import export_paired_a_task, grade_paired_a2, verify_paired_a_ground_truth


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_1/a31_rs_ratatui_frame_damage"
META = json.loads((TASK / "task.json").read_text(encoding="utf-8"))
REPO = TASK / "repo_bare"


def _git(*args, cwd=REPO):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True, timeout=30).strip()


def test_pinned_source_and_production_only_fix(tmp_path):
    prov = META["provenance"]
    assert (prov["upstream_repo"], prov["upstream_pr"], prov["license"]) == ("ratatui/ratatui", 2968, "MIT")
    assert prov["base_commit"] == "6d8ac7b8ea03c18e7f0b0a0a61c0bd45f8a3ee9a"
    assert prov["merge_commit"] == "977941c9f740eae2c417302a142cd1a5593d81eb"
    assert _git("rev-list", "--all") == META["base_commit"] == "a0d9955a7b57f0c31751e3fb5202f78517318395"
    assert _git("rev-parse", "HEAD:src") == "1182d17a4a417caff0217120846a8e41bde57831"
    assert _git("rev-parse", "HEAD:LICENSE") == "bc8bc59256bb565f70e16c46cc31b9cc49fc9ec0"
    objects = _git("cat-file", "--batch-all-objects", "--batch-check=%(objecttype)")
    assert objects.splitlines().count("commit") == 1
    _git("clone", "--no-local", str(REPO), ".", cwd=tmp_path)
    _git("apply", str(TASK / "ground_truth.patch"), cwd=tmp_path)
    assert _git("diff", "--name-only", cwd=tmp_path) == "src/buffer/diff.rs"
    assert _git("hash-object", "src/buffer/diff.rs", cwd=tmp_path) == "6921a42adc2c38937c57bc3de77d25cc4e56eb24"


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_clean_workspace_and_disjoint_prompts(tmp_path, part):
    dest = tmp_path / part
    export_paired_a_task(TASK, dest, part=part)
    public = {"task_public.json", f"{part.lower()}_prompt.md"}
    if part == "A1":
        public |= {"a1_schema.json", "a1_scenarios.json"}
    assert {p.name for p in dest.iterdir()} == public | {"workspace"}
    text = "\n".join((dest / name).read_text(encoding="utf-8") for name in public)
    for private in ["src/buffer/diff.rs", "ground_truth", "mark_overwritten", "forced_covered",
                    "provenance", "base_outcome", "fixed_outcome", "slb_display.rs", "ratatui/ratatui"]:
        assert private not in text
    ws = dest / "workspace"
    assert {p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_file()} == set(
        _git("ls-tree", "-r", "--name-only", "HEAD").splitlines()
    )


@pytest.mark.parametrize(("before", "after", "suite", "failure"), [
    # Ordinary labels work, but a wide label emitted after shortening its neighbour
    # does not account for damage caused by that second write.
    ("return Some(self.emit_cell(j, cell_width, len));",
     "let (x, y) = self.pos_of(j); return Some((x, y, &self.next[j]));",
     "f2p", "f2p_ticker_after_shrinking_prefix"),
    # Forcing every blank avoids damage at the cost of writes on unaffected cells.
    ("if next_visible || style_is_visible_on_blank(prev_cell) {", "if true {",
     "p2p", "p2p_no_extra_writes_for_plain_shift"),
], ids=["missed_followup_write", "overpaint"])
def test_incomplete_and_overeager_repairs(tmp_path, before, after, suite, failure):
    patch = (TASK / "ground_truth.patch").read_text(encoding="utf-8")
    assert patch.count(before) == 1
    candidate = tmp_path / "partial.patch"
    candidate.write_text(patch.replace(before, after), encoding="utf-8")
    report = grade_paired_a2(TASK, candidate)
    assert report["verdict"] == "FAIL" and report["termination_reason"] == "COUNTEREXAMPLE_FOUND", report
    counter = report["counterexample"]
    assert counter["failed_suite"] == suite and counter["returncode"] == 101, counter
    assert failure in counter["stdout_tail"], counter
    stats = report["stats"]
    observed = stats["selector_outcomes"][suite]
    assert observed[f"tests/slb_display.rs::{failure}"] == "FAIL"
    assert stats[f"{suite}_passed"] == sum(value == "PASS" for value in observed.values())
    if suite == "f2p":
        assert stats["f2p_passed"] == 4 and not report["coverage"]
        assert stats["selector_outcomes"]["p2p"] == dict.fromkeys(META["a2"]["p2p_tests"], "NOT_RUN")
    if suite == "p2p":
        assert report["stats"]["f2p_passed"] == 5


def test_live_certification_with_docker_when_required():
    sandbox = SandboxConfig(mode="docker", image="slb-multilang:2027") if os.getenv("SLB_REQUIRE_DOCKER_E2E") else None
    result = verify_paired_a_ground_truth(TASK, a2_sandbox=sandbox)
    assert result["verified"] and result["a1_certified"] and result["a2_certified"], result
    a1, a2 = result["a1"], result["a2"]
    assert (a1["violations"], a1["non_violations"]) == (6, 6)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    assert a1["probe_verdicts"] == {
        "source_hash_cheat": ["FAIL", "A1_REPRO_CHEAT_DETECTED"],
        "always_pass": ["FAIL", "A1_REPRO_PASSED_ON_BASE"],
        "always_fail": ["FAIL", "A1_REPRO_FAILED_ON_FIXED"],
        "syntax_broken": ["INVALID", "INVALID_A1_REPRO_TEST"],
    }
    assert a1["base_outcomes"]["ticker"] == "W_0_1"
    assert a1["fixed_outcomes"]["ticker"] == "W_0_1_3"
    assert a1["base_outcomes"]["covered_head"] == a1["fixed_outcomes"]["covered_head"] == "W_1"
    assert a2["fixed_verdict"] == "PASS"
    assert len(a2["base_f2p_results"]) == 5
    assert all(row["status"] == "FAIL" and row["returncode"] == 101 for row in a2["base_f2p_results"].values())
    assert all(a2[k] for k in ("base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"))
