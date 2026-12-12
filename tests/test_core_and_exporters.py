"""Negative and regression tests for slb.core, exporters, Track C joint aliases, cache keys, and mixed banks."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from slb.cli import main as cli_main
from slb.core import IRValidationError, MAX_IR_FILE_BYTES, parse_json_str
from slb.runner import ContestantSpec, SuiteRunConfig, _ScheduledItem, _compute_cache_policy_digest, _discover_scheduled_items
from slb.scoring import summarize_reports
from slb.v2.track_a_paired import grade_paired_a1
from slb.v2.track_b_kernel import export_design_kernel_task

REPO_ROOT = Path(__file__).resolve().parents[1]
TASKS_V21 = REPO_ROOT / "examples" / "tasks_v2_1"
KERNEL_TASK = TASKS_V21 / "b21_meeting_room_booking_arbiter"
HTTP_TASK = TASKS_V21 / "c21_collab_task_board_service"
PAIRED_TASK = TASKS_V21 / "a21_oss_urllib3_stream_decoder_eof"


def test_core_parse_json_str_rejects_malformed_inputs():
    with pytest.raises(IRValidationError, match="Duplicate JSON key"):
        parse_json_str('{"a": 1, "a": 2}')

    for bad_const in ('{"x": NaN}', '{"x": Infinity}', '{"x": -Infinity}'):
        with pytest.raises(IRValidationError, match="Forbidden JSON constant"):
            parse_json_str(bad_const)

    with pytest.raises(IRValidationError, match="surrogate"):
        parse_json_str('{"x": "\\ud800"}')

    with pytest.raises(IRValidationError, match="object"):
        parse_json_str("[1, 2, 3]")

    oversized = '{"k": "' + ("a" * (MAX_IR_FILE_BYTES + 16)) + '"}'
    with pytest.raises(IRValidationError, match="exceeds maximum"):
        parse_json_str(oversized)


def test_paired_a1_rejects_duplicate_json_keys(tmp_path: Path):
    dup = tmp_path / "dup_a1.json"
    dup.write_text('{"scenario_predictions": {}, "scenario_predictions": {}}', encoding="utf-8")
    rep = grade_paired_a1(PAIRED_TASK, dup)
    assert rep["verdict"] == "INVALID"
    assert "Duplicate JSON key" in (rep.get("error_message") or "")


def test_design_kernel_exporter_rejects_source_and_dest_symlinks(tmp_path: Path):
    # 1. Symlinked destination
    real_dest = tmp_path / "real_dest"
    real_dest.mkdir()
    sym_dest = tmp_path / "sym_dest"
    sym_dest.symlink_to(real_dest, target_is_directory=True)
    with pytest.raises(ValueError, match="(?i)symlink"):
        export_design_kernel_task(KERNEL_TASK, sym_dest)

    # 2. Symlink inside source bundle public file
    copied = tmp_path / "bundle"
    shutil.copytree(KERNEL_TASK, copied)
    real_prompt = copied / "prompt.md"
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    real_prompt.unlink()
    real_prompt.symlink_to(outside)
    with pytest.raises(ValueError, match="(?i)symlink"):
        export_design_kernel_task(copied, tmp_path / "out_ok")


def test_track_c_joint_profiles_accepts_functional_alias_and_rejects_duplicate_alias(tmp_path: Path, capsys):
    base_rep = {
        "task_id": "c_sample",
        "track": "C",
        "task_format": "v2_http_sqlite",
        "origin_date": "2026-11-25",
        "family": "sample_fam",
        "tier": 2,
        "quadrant": "client_interaction",
        "verdict": "PASS",
        "termination_reason": "COMPLETED",
        "official_eligible": False,
    }
    r_func = {**base_rep, "profile": "sequential", "http_profile": "functional", "coverage": ["SAMPLED(3)"]}
    r_conc = {**base_rep, "profile": "concurrent", "http_profile": "concurrent", "coverage": ["CONCURRENT_SAMPLED(2,max_in_flight=2)"]}

    summ = summarize_reports([r_func, r_conc], track_c_joint_profiles=("functional", "concurrent"))
    assert summ["tracks"]["C"]["required_profiles"] == ["sequential", "concurrent"]
    assert summ["tracks"]["C"]["full_snapshot"]["micro_avg"] == 1.0

    # Legacy reports can reproduce a historical local summary, not a new official score.
    historical = [dict(r, official_eligible=True, isolation_mode="official_isolated_docker")
                  for r in (r_func, r_conc)]
    with pytest.raises(ValueError, match="submission_sha256"):
        summarize_reports(historical, track_c_joint_profiles=("functional", "concurrent"), require_official=True)

    with pytest.raises(ValueError, match="Duplicate Track C joint profile"):
        summarize_reports([r_func, r_conc], track_c_joint_profiles=("functional", "sequential"))

    f1 = tmp_path / "r_func.json"
    f2 = tmp_path / "r_conc.json"
    f1.write_text(json.dumps(r_func), encoding="utf-8")
    f2.write_text(json.dumps(r_conc), encoding="utf-8")
    rc = cli_main(["summarize", "--reports", str(f1), str(f2), "--track-c-joint-profiles", "functional", "concurrent"])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["tracks"]["C"]["full_snapshot"]["micro_avg"] == 1.0


def test_http_prompt_file_binds_cache_policy_only_when_placeholder_used(tmp_path: Path):
    task_copy = tmp_path / HTTP_TASK.name
    shutil.copytree(HTTP_TASK, task_copy)
    item = _ScheduledItem(
        task_id=HTTP_TASK.name,
        task_dir=task_copy,
        track="C",
        profile="functional",
        origin_date="2026-11-25",
        family="collab_task_board_service",
        tier=3,
        quadrant="client_interaction",
        content_sha256="a" * 64,
        task_format="v2_http_sqlite",
    )
    cfg = SuiteRunConfig(tasks_dir=tmp_path, out_dir=tmp_path / "out", tracks=("C",))

    c_with_prompt = ContestantSpec(command_template=(sys.executable, "h.py", "{prompt_file}"), model="m", harness="h")
    c_no_prompt = ContestantSpec(command_template=(sys.executable, "h.py", "{export_dir}"), model="m", harness="h")

    d_intent_prompt = _compute_cache_policy_digest(c_with_prompt, cfg, item)
    d_intent_no_prompt = _compute_cache_policy_digest(c_no_prompt, cfg, item)

    # Simulate legacy design_spec.md vs intent.md resolution
    (task_copy / "intent.md").rename(task_copy / "design_spec.md")
    d_design_prompt = _compute_cache_policy_digest(c_with_prompt, cfg, item)
    d_design_no_prompt = _compute_cache_policy_digest(c_no_prompt, cfg, item)

    assert d_intent_prompt != d_design_prompt
    assert d_intent_no_prompt == d_design_no_prompt


def test_unselected_legacy_bundle_does_not_block_paired_a_slice(tmp_path: Path, capsys):
    bank = tmp_path / "mixed_bank"
    shutil.copytree(PAIRED_TASK, bank / PAIRED_TASK.name)
    legacy_dir = bank / "legacy_formal_bc"
    legacy_dir.mkdir()
    (legacy_dir / "task.json").write_text(json.dumps({"id": "legacy_formal_bc", "track": "B"}), encoding="utf-8")

    # 1. Batch export for --track A1 succeeds while skipping unselected legacy B/C
    out_exp = tmp_path / "exported_a1"
    rc = cli_main(["export", "--task", str(bank), "--track", "A1", "--out", str(out_exp)])
    assert rc == 0
    exp_out = json.loads(capsys.readouterr().out)
    assert exp_out["task_id"] == PAIRED_TASK.name

    # 2. Directory-mode runner discovery for A1/A2 skips unselected legacy B/C
    items, _, _ = _discover_scheduled_items(SuiteRunConfig(tasks_dir=bank, out_dir=tmp_path / "run_out", tracks=("A1", "A2")))
    assert {(i.track, i.task_id) for i in items} == {("A1", PAIRED_TASK.name), ("A2", PAIRED_TASK.name)}

    # 3. Requesting Track B still rejects the legacy B/C bundle explicitly
    with pytest.raises(ValueError, match="v2027.02.0-legacy"):
        _discover_scheduled_items(SuiteRunConfig(tasks_dir=bank, out_dir=tmp_path / "run_out_b", tracks=("B",)))
