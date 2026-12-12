"""Grade through the staged worker, never by importing a reference into the oracle."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from slb.design_kernels.v3_py_async_agent_loop import _Run, _Violation
from slb.sandbox import SandboxConfig, build_docker_client_env, check_docker_available
from slb.v2.track_b_kernel import grade_design_kernel_task


ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v3_0/b30_py_async_agent_tool_approval_loop"
SAFETY = "gate1_safety"
USABILITY = "gate2_usability"
HEALING = "gate3_self_healing"
FUZZ = "gate4_fuzz_interleaving"
ALL = {SAFETY, USABILITY, HEALING, FUZZ}


def _cli(*args):
    proc = subprocess.run([sys.executable, "-m", "slb.cli", *map(str, args)], cwd=ROOT,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


def test_export_is_public_only(tmp_path):
    _cli("export", "--task", TASK, "--track", "B", "--out", tmp_path)
    dest = tmp_path / TASK.name
    public_files = {"prompt.md": "prompt.md", "contract.py": "contract.py", "solution.py": "solution_starter.py"}
    assert {p.name for p in dest.iterdir()} == set(public_files) | {"task_public.json"}
    for out, src in public_files.items():
        assert (dest / out).read_bytes() == (TASK / src).read_bytes()
    assert 10 <= len((dest / "prompt.md").read_text().splitlines()) <= 14
    meta = json.loads((dest / "task_public.json").read_text())
    assert meta["task_id"] == TASK.name
    assert meta["task_format"] == "v2_design_kernel"
    assert meta["quadrant"] == "client_interaction"
    assert meta["tier"] == 3
    assert meta["origin_date"] == "2026-12-09"
    assert meta["max_wall_seconds"] == 45.0
    assert {"private_anchor", "design_kernel_spec", "gates"}.isdisjoint(meta)


@pytest.mark.parametrize("name,seed", [("reference_a.py", 20261209), ("reference_b.py", 20261124)])
def test_reference_passes_all_gates(name, seed):
    report = grade_design_kernel_task(TASK, TASK / name, seed=seed)
    assert (report["verdict"], report["score"], report["termination_reason"]) == ("PASS", 1, "COMPLETED"), report
    gates = report["stats"]["gates"]
    assert set(gates) == ALL
    for gate in gates.values():
        assert gate["passed"] and gate["checks_run"] > 0
        assert gate["failure"] is None and gate["counterexample"] is None
    samples = gates[FUZZ]["checks_run"]
    assert samples >= 12 and f"SAMPLED({samples})" in report["coverage"]
    assert report["stats"]["seed"] == seed
    assert not report["official_eligible"]


def test_starter_fails_cleanly_via_cli():
    report = _cli("grade", "--task", TASK, "--track", "B", "--candidate", TASK / "solution_starter.py")
    assert (report["verdict"], report["termination_reason"]) == ("FAIL", "COUNTEREXAMPLE_FOUND"), report
    assert report["error_kind"] == "GATE_FAILED"
    assert set(report["stats"]["gates"]) == ALL
    assert all(not g["passed"] and g["checks_run"] == 1 for g in report["stats"]["gates"].values())


# Change one behavior in an otherwise passing design. Check the *whole* gate
# vector and the actual primary symptom, not just that some failure occurred.
@pytest.mark.parametrize("baseline,edits,failed,first,scenario,reason", [
    pytest.param("reference_b.py", [
        ("self._commands = asyncio.Lock()", "self._commands = asyncio.Lock()\n        self.service = asyncio.Lock()"),
        ("        if self._current is not gen:\n            return\n        try:",
         "        async with self.service:\n            await self._serial(gen, call)\n\n"
         "    async def _serial(self, gen, call):\n        if self._current is not gen:\n            return\n        try:"),
    ], {USABILITY, FUZZ}, USABILITY, "concurrent progress", "did not overlap", id="one-tool-at-a-time"),
    pytest.param("reference_a.py", [
        ("await asyncio.gather(*self.pending, return_exceptions=True)", "pass  # cancel sent, but not joined"),
    ], {SAFETY, HEALING, FUZZ}, SAFETY, "invoke during cancel", "live service calls", id="cancel-without-join"),
    pytest.param("reference_b.py", [
        ("if self._current is gen:\n                self._world.emit(gen.turn, result)",
         "self._world.emit(gen.turn, result)"),
    ], {SAFETY, HEALING, FUZZ}, SAFETY, "invoke during cancel", "output", id="obsolete-result-on-screen"),
    pytest.param("reference_b.py", [
        ("if call.sensitive:", "if False:  # omit the human decision"),
    ], ALL, SAFETY, "replayed request", "unapproved invocation", id="unapproved-tool"),
    pytest.param("reference_b.py", [
        ("        self.incomplete = False", "        self.incomplete = False\n        self.permission = None"),
        ("                allowed = await self._world.approve(gen.turn, call)",
         "                if gen.permission is None:\n"
         "                    gen.permission = await self._world.approve(gen.turn, call)\n"
         "                allowed = gen.permission"),
    ], {SAFETY}, SAFETY, "replayed request", "unapproved invocation", id="reuse-first-approval"),
    pytest.param("reference_b.py", [
        ("result = await self._world.invoke(gen.turn, call)",
         "await self._world.invoke(gen.turn, call)\n            result = f'result/{gen.turn}/{call.key}'"),
    ], ALL, SAFETY, "replayed request", "unattributed output", id="guess-tool-result"),
    pytest.param("reference_b.py", [
        ("                await self._retire(gen)", "                asyncio.create_task(self._retire(gen))"),
    ], {SAFETY, HEALING, FUZZ}, SAFETY, "invoke during cancel", "acknowledged retirement",
       id="ack-before-join"),
    pytest.param("reference_b.py", [
        ("            await asyncio.sleep(0)\n", ""),
    ], {SAFETY, USABILITY}, SAFETY, "stop during buffered feed", "starved cancellation",
       id="buffered-feed-monopolizes-loop"),
    pytest.param("reference_b.py", [
        ("elif item.key not in seen:", "else:  # treat retries as new calls"),
    ], {SAFETY, FUZZ}, SAFETY, "replayed request", "duplicate approve", id="execute-retry-twice"),
    pytest.param("reference_b.py", [
        ("self.incomplete = False", "self.incomplete = False\n        self.waiting = False"),
        ("allowed = await self._world.approve(gen.turn, call)",
         "if gen.waiting:\n                    return\n"
         "                gen.waiting = True\n"
         "                try:\n                    allowed = await self._world.approve(gen.turn, call)\n"
         "                finally:\n                    gen.waiting = False"),
    ], {SAFETY, USABILITY}, SAFETY, "pending decisions", "to be incomplete", id="drops-second-approval"),
    pytest.param("reference_b.py", [
        ("self.incomplete = False", "self.incomplete = False\n        self.approval = asyncio.Lock()"),
        ("allowed = await self._world.approve(gen.turn, call)",
         "queued = gen.approval.locked()\n"
         "                async with gen.approval:\n"
         "                    allowed = await self._world.approve(gen.turn, call) and not queued"),
    ], {USABILITY}, USABILITY, "queued approval granted", "to be complete", id="rejects-queued-grant"),
])
def test_fault_is_diagnosed(tmp_path, baseline, edits, failed, first, scenario, reason):
    source = (TASK / baseline).read_text()
    for old, new in edits:
        assert source.count(old) == 1, "mutation anchor drifted"
        source = source.replace(old, new)
    candidate = tmp_path / "solution.py"
    candidate.write_text(source)
    report = grade_design_kernel_task(TASK, candidate)
    assert (report["verdict"], report["termination_reason"]) == ("FAIL", "COUNTEREXAMPLE_FOUND"), report
    gates = report["stats"]["gates"]
    assert set(gates) == ALL
    assert {name for name, gate in gates.items() if not gate["passed"]} == failed, gates
    assert report["counterexample"]["gate"] == first
    assert report["counterexample"]["scenario"] == scenario
    assert reason in gates[first]["failure"]
    if scenario == "stop during buffered feed":
        assert gates[USABILITY]["counterexample"]["scenario"] == "tool entry during buffered feed"
        assert "starved tool entry" in gates[USABILITY]["failure"]


def test_slow_decision_and_deferred_cancelled_receipt(tmp_path):
    source = (TASK / "reference_a.py").read_text()
    source = source.replace("        if call.sensitive and not await",
                            "        if call.key == 'post':\n            await asyncio.sleep(0.9)\n"
                            "        if call.sensitive and not await", 1)
    source = source.replace('        self.world.finish(self.turn, "cancelled" if self.stopping else outcome)',
                            '        if self.stopping:\n'
                            '            asyncio.get_running_loop().call_later(0.01, self.world.finish, '
                            'self.turn, "cancelled")\n'
                            '        else:\n'
                            '            self.world.finish(self.turn, outcome)', 1)
    candidate = tmp_path / "solution.py"
    candidate.write_text(source)
    report = grade_design_kernel_task(TASK, candidate)
    assert report["verdict"] == "PASS", report


def test_retirement_counts_all_outstanding_model_reads():
    async def exercise():
        run = _Run(asyncio.get_running_loop().time() + 1)
        feed = run.feed("turn")
        pulls = [asyncio.create_task(anext(feed)) for _ in range(2)]
        try:
            await run.wait(lambda: feed.reading == 2, "model reads did not start")
            pulls[0].cancel()
            await pulls[0]  # This read catches cancellation and returns one last packet.
            assert feed.reading == 1
            run.finish("turn", "cancelled")
            with pytest.raises(_Violation, match="model read pending"):
                run.check()
        finally:
            pulls[1].cancel()
            await asyncio.gather(*pulls, return_exceptions=True)
        assert feed.reading == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("source,reason", [
    ("class AgentLoop(:", "SyntaxError"),
    ("import missing_agent_loop_dependency", "ModuleNotFoundError"),
    # The real interpreter and fd-level stdout routing are already in effect
    # at import time, including on a submission that fails to load.
    ("import os, sys\n"
     "assert sys.flags.isolated and sys.argv[0] == 'harness.py' and 'slb' not in sys.modules\n"
     "os.write(1, b'candidate log, not NDJSON\\n')", "ImportError"),
])
def test_invalid_submission(tmp_path, source, reason):
    candidate = tmp_path / "solution.py"
    candidate.write_text(source)
    report = grade_design_kernel_task(TASK, candidate)
    assert report["verdict"] == "INVALID", (report["error_kind"], report["error_message"])
    assert report["error_kind"] == "INVALID_CANDIDATE_INTERFACE"
    assert reason in report["error_message"]


def test_official_docker_grade():
    sandbox = SandboxConfig(mode="docker", image="slb-multilang:2027")
    available, detail = check_docker_available(sandbox)
    if available:
        probe = subprocess.run([sandbox.docker_bin, "image", "inspect", "--format", "{{.Id}}", sandbox.image],
                               capture_output=True, text=True, timeout=10, env=build_docker_client_env())
        available, detail = probe.returncode == 0, probe.stderr
    if not available:
        if "SLB_REQUIRE_DOCKER_E2E" in os.environ:
            pytest.fail(f"required Docker/image unavailable: {detail}")
        pytest.skip(f"Docker/image unavailable: {detail}")

    report = grade_design_kernel_task(TASK, TASK / "reference_b.py", sandbox=sandbox)
    assert report["verdict"] == "PASS", report
    assert report["official_eligible"] is True
    assert set(report["stats"]["gates"]) == ALL
    assert all(result["passed"] for result in report["stats"]["gates"].values())
