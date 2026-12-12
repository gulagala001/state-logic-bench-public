"""Offline calibration of the bounded Go fanout design kernel."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task

ID = "b22_go_backpressure_fanout_router"
TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2" / ID
STARTER = TASK / "solution_starter.go"
REFERENCE_A = TASK / "references/reference_a.go"
REFERENCE_B = TASK / "references/reference_b.go"
GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)
SAFETY, USABILITY, HEALING, FUZZ = GATES
PUBLIC = {
    "task_format": "v2_design_kernel", "track": "B", "language": "go", "task_id": ID,
    "origin_date": "2026-11-26", "family": "go_backpressure_fanout", "tier": 3,
    "quadrant": "system_tools_lang", "max_wall_seconds": 90.0,
    "files": {"prompt": "prompt.md", "contract": "contract.go", "solution": "solution.go"},
}


@pytest.fixture(scope="module", autouse=True)
def _share_go_build_cache():
    # Workers have a fresh HOME. Reuse Go's content-addressed build cache so
    # the calibration cases need not each compile the standard library.
    with pytest.MonkeyPatch.context() as patch:
        if not os.environ.get("GOCACHE"):
            result = subprocess.run(["go", "env", "GOCACHE"], check=True, capture_output=True,
                                    text=True, timeout=10)
            patch.setenv("GOCACHE", result.stdout.strip())
        yield


def _cli(*args):
    command = [str(Path(sys.executable).with_name("slb")), *map(str, args)]
    result = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=105)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def _assert_pass(report):
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    assert report["task_id"] == ID
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for result in gates.values():
        assert result["checks_run"] > 0
        assert result == {"passed": True, "checks_run": result["checks_run"],
                          "failure": None, "counterexample": None}
    count = gates[FUZZ]["checks_run"]
    assert count >= 20
    assert report["coverage"] == [f"SAMPLED({count})"]


def _assert_gate_failure(report, gate, scenario, reason):
    assert (report["verdict"], report["termination_reason"], report["score"], report["error_kind"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0, "GATE_FAILED",
    ), report
    assert report["counterexample"]["gate"] == gate, report
    results = report["stats"]["gates"]
    for earlier in GATES[:GATES.index(gate)]:
        assert results[earlier]["passed"], report
    result = results[gate]
    assert not result["passed"] and result["checks_run"] > 0, report
    assert reason in result["failure"], report
    witness = result["counterexample"]
    assert witness["scenario"] == scenario and witness["trace"], report
    return witness


def test_public_export_is_an_exact_whitelist(tmp_path):
    root = tmp_path / "export"
    dest = root / ID
    exported = export_design_kernel_task(TASK, root)
    assert exported == {**PUBLIC, "export_dir": str(dest.resolve())}
    mapping = {"prompt.md": "prompt.md", "go.mod": "go.mod", "contract.go": "contract.go",
               "solution.go": "solution_starter.go"}
    assert {p.relative_to(root).as_posix() for p in root.rglob("*")} == {
        ID, *(f"{ID}/{name}" for name in (*mapping, "task_public.json")),
    }
    for name, source in mapping.items():
        path = dest / name
        assert path.is_file() and not path.is_symlink()
        assert path.read_bytes() == (TASK / source).read_bytes()
    metadata = dest / "task_public.json"
    assert not metadata.is_symlink()
    assert json.loads(metadata.read_text(encoding="utf-8")) == PUBLIC
    assert (dest / "go.mod").read_text(encoding="utf-8").split() == [
        "module", "slb_b22_go_fanout", "go", "1.22",
    ]
    with pytest.raises(FileExistsError):
        export_design_kernel_task(TASK, root)


@pytest.mark.parametrize("reference", [REFERENCE_A, REFERENCE_B], ids=lambda path: path.stem)
def test_two_independent_references_pass(reference):
    _assert_pass(grade_design_kernel_task(TASK, reference))


def test_compile_error_is_not_a_gate_kill(tmp_path):
    candidate = tmp_path / "broken.go"
    candidate.write_text("package main\nfunc NewRouter(\n", encoding="utf-8")
    report = grade_design_kernel_task(TASK, candidate)
    assert (report["verdict"], report["termination_reason"], report["error_kind"]) == (
        "INVALID", "COMPLETED", "INVALID_CANDIDATE_INTERFACE",
    ), report
    assert "go build failed" in report["error_message"], report


def test_cli_grade_from_public_workspace(tmp_path):
    exported = _cli("export", "--task", TASK, "--out", tmp_path / "export")
    workspace = Path(exported["export_dir"])
    subprocess.run(["go", "test", "./..."], cwd=workspace, check=True, capture_output=True, timeout=60,
                   env={**os.environ, "GOTOOLCHAIN": "local", "GOPROXY": "off", "GOWORK": "off"})
    (workspace / "solution.go").write_bytes(REFERENCE_B.read_bytes())
    out = tmp_path / "report.json"
    report = _cli("grade", "--task", TASK, "--candidate", workspace, "--out", out, "--fail-on-non-pass")
    _assert_pass(report)
    assert json.loads(out.read_text(encoding="utf-8")) == report


def test_starter_fails_on_the_first_overflow():
    report = grade_design_kernel_task(TASK, STARTER)
    witness = _assert_gate_failure(report, SAFETY, "capacity-overflow", "unexpected inspect result")
    assert witness["trace"][-1]["request"]["command"] == {"op": "inspect", "id": "reader"}


# Mutants change the behavior of a passing implementation without changing its
# ABI. A build failure, crash or a failure in an earlier gate isn't a kill.
@pytest.mark.parametrize(("before", "after", "gate", "scenario", "reason"), [
    pytest.param(
        "s.dropped++", "s.dropped += 2",
        SAFETY, "capacity-overflow", "unexpected inspect result", id="double-count-overflow",
    ),
    pytest.param(
        "if t.head == 0 {\n\t\t\tdelete(r.topics, t.name)\n\t\t}", "delete(r.topics, t.name)",
        USABILITY, "slow-subscriber-progress", "unexpected publish result", id="forget-orphan-topic",
    ),
    pytest.param(
        "cursor < t.head && cursor+1 < t.oldestRetained()",
        "cursor < t.head && cursor+1 <= t.oldestRetained()",
        HEALING, "expiry-and-resync", "unexpected replay result", id="reject-oldest-valid-replay",
    ),
    pytest.param(
        'if r.closed {\n\t\t\treturn Result{Code: "ok"}\n\t\t}\n\t\tr.closed = true',
        "r.closed = !r.closed",
        FUZZ, "recurrent-close-race", "no legal linearization", id="reopen-on-second-close",
    ),
])
def test_targeted_mutants_fail_at_the_intended_gate(tmp_path, before, after, gate, scenario, reason):
    source = REFERENCE_A.read_text(encoding="utf-8")
    assert source.count(before) == 1, before
    candidate = tmp_path / "solution.go"
    candidate.write_text(source.replace(before, after, 1), encoding="utf-8")
    _assert_gate_failure(grade_design_kernel_task(TASK, candidate), gate, scenario, reason)


def test_batch_oracle_requires_real_time_precedence():
    from slb.design_kernels.go_backpressure_fanout import Counterexample, Trial

    commands = ({"op": "publish", "topic": "t", "payload": "x"}, {"op": "close"})

    class RecordedCalls:
        def __init__(self, spans):
            self.spans = spans

        def call(self, request):
            assert request == {"op": "batch", "commands": list(commands)}
            return {"ok": True, "results": [{"code": "closed"}, {"code": "ok"}], "spans": self.spans}

    # Both returned codes are possible if close can linearize before publish.
    Trial(RecordedCalls([[1, 4], [2, 3]]), 2).batch(*commands)
    # The same results are impossible once publish completes before close starts.
    with pytest.raises(Counterexample, match="no legal linearization"):
        Trial(RecordedCalls([[1, 2], [3, 4]]), 2).batch(*commands)
