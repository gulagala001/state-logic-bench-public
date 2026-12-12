"""Offline evidence for the voice exercise; the oracle sees only physical I/O."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from slb.design_kernels import get_design_kernel

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/b23_ts_realtime_voice_turn_bargein_director"
REFERENCES = ("reference_event_director.ts", "reference_reconciler.ts")
SAFETY = "gate1_safety"
USABILITY = "gate2_usability"
HEALING = "gate3_self_healing"
FUZZ = "gate4_fuzz_interleaving"
GATES = (SAFETY, USABILITY, HEALING, FUZZ)


def _cli(*args: str | Path) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "slb.cli", *map(str, args)], cwd=ROOT,
        text=True, capture_output=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


@pytest.mark.parametrize("reference", REFERENCES)
def test_reference_grades_locally(reference: str) -> None:
    result = _cli("grade", "--task", TASK, "--track", "B", "--candidate", TASK / reference)
    assert result["verdict"] == "PASS", result
    assert result["score"] == 1
    assert result["termination_reason"] == "COMPLETED"
    assert result["official_eligible"] is False
    gates = result["stats"]["gates"]
    assert set(gates) == set(GATES)
    assert all(gate["passed"] and gate["checks_run"] for gate in gates.values())
    assert gates[FUZZ]["checks_run"] >= 20
    assert f'SAMPLED({gates[FUZZ]["checks_run"]})' in result["coverage"]


def test_export_has_no_grader_assets(tmp_path: Path) -> None:
    _cli("export", "--task", TASK, "--track", "B", "--out", tmp_path)
    export = tmp_path / TASK.name
    assert {p.name for p in export.iterdir()} == {"prompt.md", "contract.ts", "solution.ts", "task_public.json"}
    for dest, source in (("prompt.md", "prompt.md"), ("contract.ts", "contract.ts"),
                         ("solution.ts", "solution_starter.ts")):
        assert (export / dest).read_bytes() == (TASK / source).read_bytes()
    public = json.loads((export / "task_public.json").read_text())
    assert public == {
        "task_format": "v2_design_kernel",
        "max_wall_seconds": 45.0,
        "task_id": TASK.name,
        "track": "B",
        "language": "typescript",
        "origin_date": "2026-11-27",
        "family": "ts_voice_turn_bargein",
        "tier": 3,
        "quadrant": "client_interaction",
        "files": {"prompt": "prompt.md", "contract": "contract.ts", "solution": "solution.ts"},
    }
    assert 10 <= len((export / "prompt.md").read_text().splitlines()) <= 14


# Each candidate is a single behavior mutation of a passing reference. These
# are not oracle hooks; all checks use the same unmodified ports and scenarios.
@pytest.mark.parametrize("old,new,gate,scenario,code", [
    pytest.param(
        "if (reply.ticket) this.world.flush();", "// Upstream cancellation alone is not a speaker flush.",
        SAFETY, "take_floor", "late_handoff", id="never-flushes-device",
    ),
    pytest.param(
        "if (!reply || reply.ticket?.id !== event.ticket) return;",
        "if (!reply || !reply.ticket) return;",
        SAFETY, "take_floor", "speaker_overlap", id="stale-playback-receipt",
    ),
    pytest.param(
        "      case \"offer\": case \"decision\": {\n        if (!reply || event.reply !== reply.handle) return;",
        "      case \"offer\": case \"decision\": {\n"
        "        if (event.kind === \"decision\" && event.allow && reply?.handle !== event.reply) {\n"
        "          this.world.run(event.reply, event.call); return;\n"
        "        }\n        if (!reply || event.reply !== reply.handle) return;",
        SAFETY, "take_floor", "stale_action", id="late-yes-revives-abandoned-write",
    ),
    pytest.param(
        "call.job?.subscribers.delete(call);",
        "// Leave obsolete subscriptions wired to the model callback.",
        SAFETY, "take_floor", "stale_result", id="abandoned-tool-callback-still-publishes",
    ),
    pytest.param(
        "const FLOOR_DWELL = 120;", "const FLOOR_DWELL = 32;",
        USABILITY, "noise_and_parallel", "false_bargein", id="kills-speech-on-brief-noise",
    ),
    pytest.param(
        "if (!job) {\n      job =", "if (!job) {\n"
        "      if (this.jobs.size) return;\n      job =",
        USABILITY, "noise_and_parallel", "tool_starved", id="globally-serializes-reads",
    ),
    pytest.param(
        "const PLAY_PATIENCE = 350;", "const PLAY_PATIENCE = 20000;",
        HEALING, "silent_player", "silent_player_retained", id="waits-forever-for-speaker",
    ),
    pytest.param(
        "const AUDIO_PATIENCE = 900;", "const AUDIO_PATIENCE = 20000;",
        HEALING, "silent_synth", "silent_synth_retained", id="waits-forever-for-synth",
    ),
    pytest.param(
        "        this.link = event.link;", "        this.reads.clear();\n        this.link = event.link;",
        FUZZ, "interleave", "result_lost", id="loses-reusable-lookup-only-on-reconnect",
    ),
])
def test_targeted_counterexample(tmp_path: Path, old: str, new: str, gate: str, scenario: str, code: str) -> None:
    source = (TASK / REFERENCES[0]).read_text()
    assert source.count(old) == 1, "mutation anchor drifted"
    for name in ("harness.ts", "contract.ts"):
        shutil.copyfile(TASK / name, tmp_path / name)
    (tmp_path / "solution.ts").write_text(source.replace(old, new))
    results = get_design_kernel("ts_voice_turn_bargein").evaluate_workspace(tmp_path, seed=20261124)
    failed = next((g for g in GATES if not results[g]["passed"]), None)
    assert failed == gate, {g: results[g]["failure"] for g in GATES}
    witness = results[gate]["counterexample"]
    assert (witness["scenario"], witness["code"]) == (scenario, code), witness
