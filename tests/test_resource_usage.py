"""Tests for optional contestant resource usage (wall time + token usage) capture and summary aggregation."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from slb.runner import ContestantSpec, SuiteRunConfig, render_summary_markdown, run_benchmark_suite
from slb.scoring import summarize_reports

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_dsh_usage_sums_only_current_session_and_linked_descendants(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT / "examples/harnesses"))
    import dsh_contestant as dsh

    monkeypatch.setenv("HOME", str(tmp_path))
    cwd = (tmp_path / "job").resolve()
    slug = "--" + str(cwd).lstrip("/").replace("/", "-") + "--"
    sessions = tmp_path / ".dsh" / "sessions" / slug

    def write(name, parent, created, values):
        directory = sessions / name
        directory.mkdir(parents=True)
        events = [
            {"type": "session", "id": name, "cwd": str(cwd), "createdAt": created, "parentSession": parent},
            {"type": "step/end", "data": {"usage": {"inputTokens": 9999}}},
            *[{"type": "assistant/message", "data": {"usage": {"inputTokens": v, "outputTokens": 1}}}
              for v in values],
        ]
        code = """const z = require('node:zlib');
        for (const e of JSON.parse(process.argv[1]))
          process.stdout.write(z.zstdCompressSync(Buffer.from(JSON.stringify(e) + '\\n')));"""
        (directory / "session.v4.jsonl.zstd").write_bytes(
            subprocess.check_output(["node", "-e", code, json.dumps(events)])
        )

    write("old", None, 1000, [999])
    write("main", None, 10000, [1, 2])
    write("child", "main", 11000, [3])
    write("grandchild", "child", 12000, [4])
    write("unrelated", "old", 13000, [999])
    result = dsh.parse_dsh_session_usage(cwd, min_mtime=10)
    assert result["input_tokens"] == 10 and result["output_tokens"] == 4
    assert result["total_tokens"] == 14 and result["sessions"] == 3 and result["steps"] == 4
    write("concurrent", None, 14000, [999])
    assert dsh.parse_dsh_session_usage(cwd, min_mtime=10) is None


def test_dsh_disables_delegation_per_invocation_without_changing_model(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import yaml

    monkeypatch.syspath_prepend(str(REPO_ROOT / "examples/harnesses"))
    import dsh_contestant as dsh

    recorded = []
    task = SimpleNamespace(cwd=tmp_path, export_dir=tmp_path, prompt="test", contestant_env=lambda: {})
    monkeypatch.setattr(dsh, "_prepare_task", lambda *_: task)
    monkeypatch.delenv("SLB_CONTESTANT_MODEL", raising=False)
    monkeypatch.delenv("SLB_USAGE_PATH", raising=False)

    def capture(command, **_):
        recorded.append(yaml.safe_load(Path(command[command.index("--patch") + 1]).read_text()))
        return 2, "", ""

    monkeypatch.setattr(dsh, "_run_streaming", capture)
    argv = ["dsh_contestant", "--export-dir", str(tmp_path), "--output", str(tmp_path / "answer"),
            "--track", "B", "--dsh-bin", sys.executable]
    for extra in ([], ["--no-subagents"]):
        monkeypatch.setattr(sys, "argv", argv + extra)
        assert dsh.main() == 2
    assert recorded[0] == recorded[1][:1]
    assert {x["id"] for x in recorded[1][1:] if x["disabled"]} == {
        "tool-subagent", "tool-subagent-fork", "tool-subagent-control", "tool-agent-team",
    }


def _make_stub_contestant_script(path: Path) -> None:
    path.write_text(
        """
import json, os, shutil, sys
from pathlib import Path

export_dir = Path(sys.argv[1])
output_path = Path(sys.argv[2])
ref_path = Path(sys.argv[3])
shutil.copyfile(ref_path, output_path)

usage_path = os.environ.get("SLB_USAGE_PATH")
if usage_path:
    Path(usage_path).write_text(json.dumps({
        "input_tokens": 12000,
        "output_tokens": 3500,
        "cache_read_tokens": 4500,
        "total_tokens": 20000,
        "steps": 4,
        "cost_usd": 0.125,
        "source": "stub_harness",
    }), encoding="utf-8")
""".strip()
        + "\n",
        encoding="utf-8",
    )


def test_runner_captures_optional_usage_and_summarizes(tmp_path: Path) -> None:
    stub = tmp_path / "stub_contestant.py"
    _make_stub_contestant_script(stub)
    ref_b = (
        REPO_ROOT
        / "examples"
        / "tasks_v2_1"
        / "b21_agent_subagent_orchestration"
        / "references"
        / "reference_event_mailbox.py"
    )
    out_dir = tmp_path / "run_out"

    contestant = ContestantSpec(
        model="stub-model",
        harness="stub-harness",
        command_template=(sys.executable, str(stub), "{export_dir}", "{output_path}", str(ref_b)),
        knowledge_cutoff="2026-10-01",
    )
    cfg = SuiteRunConfig(
        tasks_dir=REPO_ROOT / "examples" / "tasks_v2_1",
        out_dir=out_dir,
        tracks=("B",),
        include_task_ids=("b21_agent_subagent_orchestration",),
    )

    summary = run_benchmark_suite(contestant, cfg)
    assert summary["tracks"]["B"]["full_snapshot"]["verdict_counts"]["PASS"] == 1

    rep_path = out_dir / "reports" / "B" / "b21_agent_subagent_orchestration.report.json"
    rep = json.loads(rep_path.read_text(encoding="utf-8"))
    tu = rep["runner_meta"]["token_usage"]
    assert tu["total_tokens"] == 20000
    assert tu["input_tokens"] == 12000
    assert tu["output_tokens"] == 3500
    assert tu["cache_read_tokens"] == 4500
    assert tu["steps"] == 4
    assert tu["cost_usd"] == 0.125

    res_usage = summary["resource_usage"]
    assert res_usage["wall_seconds"]["reported_items"] == 1
    assert res_usage["wall_seconds"]["total"] >= 0.0
    assert res_usage["tokens"]["reported_items"] == 1
    assert res_usage["tokens"]["total_tokens"] == 20000
    assert res_usage["tokens"]["mean_tokens"] == 20000.0
    assert res_usage["tokens"]["input_tokens"] == 12000
    assert res_usage["tokens"]["output_tokens"] == 3500
    assert res_usage["tokens"]["cache_read_tokens"] == 4500
    assert res_usage["tokens"]["cost_usd"] == 0.125
    assert res_usage["by_track"]["B"]["tokens"]["total_tokens"] == 20000

    md = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "Contestant Wall Time" in md
    assert "20,000" in md


def test_summarize_deduplicates_track_c_multi_profile_usage() -> None:
    base_meta = {
        "contestant_wall_seconds": 100.0,
        "token_usage": {"total_tokens": 50000, "input_tokens": 30000, "output_tokens": 20000},
    }
    reports = [
        {
            "task_id": "t_c",
            "track": "C",
            "profile": "sequential",
            "origin_date": "2026-11-25",
            "family": "f_c",
            "tier": 3,
            "quadrant": "business_collab_server",
            "verdict": "PASS",
            "score": 1,
            "coverage": ["SAMPLED(10)"],
            "termination_reason": "COMPLETED",
            "stats": {"elapsed_seconds": 1.2},
            "runner_meta": base_meta,
        },
        {
            "task_id": "t_c",
            "track": "C",
            "profile": "concurrent",
            "origin_date": "2026-11-25",
            "family": "f_c",
            "tier": 3,
            "quadrant": "business_collab_server",
            "verdict": "PASS",
            "score": 1,
            "coverage": ["CONCURRENT_SAMPLED(5,max_in_flight=4)"],
            "termination_reason": "COMPLETED",
            "stats": {"elapsed_seconds": 2.3},
            "runner_meta": base_meta,
        },
        {
            "task_id": "t_c",
            "track": "C",
            "profile": "crash_recovery",
            "origin_date": "2026-11-25",
            "family": "f_c",
            "tier": 3,
            "quadrant": "business_collab_server",
            "verdict": "PASS",
            "score": 1,
            "coverage": ["CRASH_RECOVERY(6/6)"],
            "termination_reason": "COMPLETED",
            "stats": {"elapsed_seconds": 3.5},
            "runner_meta": base_meta,
        },
    ]
    summary = summarize_reports(reports, track_c_joint_profiles=("sequential", "concurrent", "crash_recovery"))
    ru = summary["resource_usage"]
    # Contestant generation happened once for t_c, even though 3 profiles were graded!
    assert ru["wall_seconds"]["reported_items"] == 1
    assert ru["wall_seconds"]["total"] == 100.0
    assert ru["tokens"]["reported_items"] == 1
    assert ru["tokens"]["total_tokens"] == 50000
    # Grader elapsed time sums all 3 grading profiles.
    assert ru["grader_seconds"]["reported_items"] == 3
    assert ru["grader_seconds"]["total"] == 7.0

    md = render_summary_markdown(
        summary, reports, ContestantSpec(command_template=("echo",), model="m", harness="h")
    )
    assert "50,000" in md


def test_v2_design_kernel_verification_mode_matches_snapshot_roster() -> None:
    from slb.snapshot import load_snapshot
    from slb.v2.track_b_kernel import grade_design_kernel_task

    snap = load_snapshot(REPO_ROOT / "examples" / "snapshots" / "v2026.12.0.public.json")
    roster = snap.expected_roster(tracks_filter=["B"])
    tid = "b21_agent_subagent_orchestration"
    task_dir = REPO_ROOT / "examples" / "tasks_v2_1" / tid
    rep = grade_design_kernel_task(task_dir, task_dir / "references" / "reference_event_mailbox.py")
    assert rep["task_format"] == "v2_design_kernel"
    assert rep["verification_mode"] == "v2_design_kernel"
    # Verify summarize_reports accepts both explicit verification_mode and legacy missing verification_mode
    single_roster = {("B", tid): roster[("B", tid)]}
    rep["content_sha256"] = single_roster[("B", tid)]["content_sha256"]
    s1 = summarize_reports([rep], expected_roster=single_roster, require_content_digest=True)
    assert s1["tracks"]["B"]["full_snapshot"]["verdict_counts"]["PASS"] == 1
    rep_legacy = {k: v for k, v in rep.items() if k != "verification_mode"}
    s2 = summarize_reports([rep_legacy], expected_roster=single_roster, require_content_digest=True)
    assert s2["tracks"]["B"]["full_snapshot"]["verdict_counts"]["PASS"] == 1


def test_parse_codex_tokens_from_log_footer() -> None:
    sys.path.insert(0, str(REPO_ROOT / "examples" / "harnesses"))
    try:
        from dsh_contestant import parse_codex_tokens_from_text
    finally:
        sys.path.pop(0)
    sample = "Done.\ncodex\nWrote file.\ntokens used\n123,883\n"
    parsed = parse_codex_tokens_from_text(sample)
    assert parsed == {"total_tokens": 123883, "source": "codex_cli"}
    assert parse_codex_tokens_from_text("no tokens here") is None


def test_codex_json_events_preserve_submission_and_noncached_total() -> None:
    sys.path.insert(0, str(REPO_ROOT / "examples" / "harnesses"))
    try:
        from codex_contestant import _parse_codex_events
    finally:
        sys.path.pop(0)
    events = [
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Working"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": '{"states": []}'}},
        {"type": "turn.completed", "usage": {
            "input_tokens": 1000, "cached_input_tokens": 900,
            "cache_write_input_tokens": 40, "output_tokens": 23,
        }},
    ]
    sample = "\n".join(json.dumps(event) for event in events)
    message, usage = _parse_codex_events(sample)
    assert message == '{"states": []}'
    assert usage == {
        "source": "codex_cli_split", "input_tokens": 100, "output_tokens": 23,
        "cache_read_tokens": 900, "cache_write_tokens": 40, "total_tokens": 123,
    }
    events[-1]["usage"]["cached_input_tokens"] = 1100
    assert _parse_codex_events("\n".join(json.dumps(event) for event in events)) == (message, None)


def test_bundled_clients_check_effective_model_before_launch(tmp_path, monkeypatch):
    import pytest
    monkeypatch.syspath_prepend(str(REPO_ROOT / "examples/harnesses"))
    import codex_contestant as codex
    import dsh_contestant as dsh

    export = tmp_path / "export"
    export.mkdir()
    base = ["adapter", "--export-dir", str(export), "--track", "B", "--output", str(tmp_path / "answer")]
    launched = []

    def record(command, **kwargs):
        launched.append(command)
        return 1, "", ""

    for client, model, extra in [
        (dsh, "deepseek-v4.1-flash-1017", ["--effort", "low"]),
        (dsh, "deepseek-v4.1-flash-1017", ["--provider", "other"]),
        (codex, "step-5-global", []),
        (codex, "not-a-contestant", []),
        (codex, "gpt-6.2-sol", ["--codex-config", "model=other"]),
    ]:
        monkeypatch.setattr(client, "_run_streaming", record)
        monkeypatch.setenv("SLB_CONTESTANT_MODEL", model)
        monkeypatch.setattr(sys, "argv", base + extra)
        with pytest.raises(SystemExit) as exc:
            client.main()
        assert exc.value.code == 2
    assert not launched
    monkeypatch.setenv("SLB_CONTESTANT_MODEL", " deepseek-v4-pro-0813 ")
    monkeypatch.setattr(sys, "argv", base)
    assert dsh.main() == 2
    monkeypatch.delenv("SLB_USAGE_PATH", raising=False)
    for model, effort in [("gpt-6.3-astra", "high"), ("gpt-6.2-sol", "xhigh"),
                          ("gpt-6.1-astra", "high"), ("step-5-global", "max")]:
        monkeypatch.setenv("SLB_CONTESTANT_MODEL", model)
        monkeypatch.setattr(sys, "argv", base + ["--effort", effort])
        assert codex.main() == 1
        command, = launched
        launched.clear()
        assert command[command.index("-m") + 1] == model
        assert f'model_reasoning_effort="{effort}"' in command
        assert {"--ignore-user-config", "--ignore-rules", "--ephemeral"} <= set(command)
