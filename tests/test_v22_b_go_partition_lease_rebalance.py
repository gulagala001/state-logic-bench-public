"""Offline calibration and export audit for the Go partition lease arbiter."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task

ID = "b22_go_partition_lease_rebalance_arbiter"
TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2" / ID
STARTER = TASK / "solution_starter.go"
REFERENCE_A = TASK / "references/reference_a.go"
REFERENCE_B = TASK / "references/reference_b.go"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)
PUBLIC = {
    "task_format": "v2_design_kernel", "track": "B", "language": "go", "task_id": ID,
    "origin_date": "2026-11-26", "family": "go_partition_lease_rebalance", "tier": 3,
    "quadrant": "system_tools_lang", "max_wall_seconds": 90.0,
    "files": {"prompt": "prompt.md", "contract": "contract.go", "solution": "solution.go"},
}


@pytest.fixture(scope="module", autouse=True)
def _share_go_build_cache():
    # Workers run with fresh HOME directories; share Go's content-addressed cache.
    with pytest.MonkeyPatch.context() as patch:
        if not os.environ.get("GOCACHE"):
            cache = subprocess.run(
                ["go", "env", "GOCACHE"], check=True, capture_output=True, text=True, timeout=10,
            ).stdout.strip()
            patch.setenv("GOCACHE", cache)
        yield


def _cli(*args):
    command = [str(Path(sys.executable).with_name("slb")), *map(str, args)]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=105)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def _assert_pass(report):
    assert (report["verdict"], report["termination_reason"], report["score"]) == ("PASS", "COMPLETED", 1), report
    assert report["task_id"] == ID
    assert report["isolation_mode"] == "trusted_local_subprocess"
    assert report["official_eligible"] is False
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    assert report["error_kind"] is None and report["counterexample"] is None, report
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for result in gates.values():
        assert result["checks_run"] > 0
        assert result == {"passed": True, "checks_run": result["checks_run"],
                          "failure": None, "counterexample": None}
    count = gates[FUZZ]["checks_run"]
    assert count >= 24
    assert report["coverage"] == [f"SAMPLED({count})"]


def _assert_gate_failure(report, gate, scenario, op):
    assert (report["verdict"], report["termination_reason"], report["score"], report["error_kind"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0, "GATE_FAILED",
    ), report
    assert report["task_id"] == ID
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for name in GATES[:GATES.index(gate)]:
        assert gates[name]["passed"] is True and gates[name]["checks_run"] > 0, report
    result = gates[gate]
    assert result["passed"] is False and result["checks_run"] > 0, report
    assert result["failure"] == f"no legal linearization for {op}", report
    assert report["error_message"] == result["failure"], report
    witness = result["counterexample"]
    assert witness["scenario"] == scenario and witness["trace"], report
    assert report["counterexample"] == {**witness, "gate": gate}, report
    frame = witness["trace"][-1]
    assert frame["response"]["ok"] is True, report
    request = frame["request"]
    if op == "batch":
        assert request["op"] == "batch" and request["events"], report
    else:
        assert request["op"] == "step" and request["event"]["op"] == op, report
    return frame


def test_export_whitelist_and_no_private_artifacts(tmp_path):
    root = tmp_path / "export"
    dest = root / ID
    exported = export_design_kernel_task(TASK, root)
    assert exported == {**PUBLIC, "export_dir": str(dest.resolve())}
    mapping = {"prompt.md": "prompt.md", "go.mod": "go.mod", "contract.go": "contract.go",
               "solution.go": "solution_starter.go"}
    assert {p.relative_to(root).as_posix() for p in root.rglob("*")} == {
        ID, *(f"{ID}/{name}" for name in (*mapping, "task_public.json")),
    }
    assert dest.is_dir() and not dest.is_symlink()
    for name, source in mapping.items():
        path = dest / name
        assert path.is_file() and not path.is_symlink()
        assert path.read_bytes() == (TASK / source).read_bytes()
    metadata = dest / "task_public.json"
    assert metadata.is_file() and not metadata.is_symlink()
    assert json.loads(metadata.read_text(encoding="utf-8")) == PUBLIC
    assert (dest / "go.mod").read_text(encoding="utf-8").split() == [
        "module", "slb_b22_go_partition_lease", "go", "1.22",
    ]
    with pytest.raises(FileExistsError):
        export_design_kernel_task(TASK, root)


@pytest.mark.parametrize("reference", [REFERENCE_A, REFERENCE_B], ids=lambda p: p.stem)
def test_two_independent_references_pass(reference):
    _assert_pass(grade_design_kernel_task(TASK, reference))


def test_starter_fails_cooperative_fence():
    report = grade_design_kernel_task(TASK, STARTER)
    frame = _assert_gate_failure(report, SAFETY, "cooperative-fence", "validate_write")
    assert frame["response"]["reply"]["accepted"] is True, report


def test_compile_error_is_invalid(tmp_path):
    candidate = tmp_path / "broken.go"
    candidate.write_text("package main\nfunc NewArbiter(\n", encoding="utf-8")
    report = grade_design_kernel_task(TASK, candidate)
    assert (report["verdict"], report["termination_reason"], report["error_kind"]) == (
        "INVALID", "COMPLETED", "INVALID_CANDIDATE_INTERFACE",
    ), report
    assert "go build failed" in report["error_message"], report


def test_cli_grade_from_exported_workspace(tmp_path):
    exported = _cli("export", "--task", TASK, "--out", tmp_path / "export")
    workspace = Path(exported["export_dir"])
    (workspace / "solution.go").write_bytes(REFERENCE_B.read_bytes())
    out = tmp_path / "report.json"
    report = _cli("grade", "--task", TASK, "--candidate", workspace, "--out", out, "--fail-on-non-pass")
    _assert_pass(report)
    assert json.loads(out.read_text(encoding="utf-8")) == report


# Mutate reference A, not the grader. Each change must compile and fail at
# the intended gate after passing every earlier gate.
@pytest.mark.parametrize(("before", "after", "gate", "scenario", "op"), [
    pytest.param(
        "if p.Revoking || !matchesOwner(p, e) {",
        'if (p.Revoking && e.Op != "validate_write") || !matchesOwner(p, e) {',
        SAFETY, "cooperative-fence", "validate_write", id="validate-revoking-owner",
    ),
    pytest.param(
        '\t\tif p.Target != "" && (p.Target != e.Node || p.TargetSession != e.Session) {\n'
        '\t\t\treturn Reply{}\n\t\t}\n',
        "",
        USABILITY, "reserved-handoff", "claim", id="steal-reservation",
    ),
    pytest.param(
        'if p.Owner != "" && a.now >= p.ExpiresAt {',
        'if p.Owner != "" && a.now > p.ExpiresAt {',
        HEALING, "silent-owner", "inspect", id="hold-at-expiry",
    ),
    pytest.param(
        "a.release(p, p.ExpiresAt)",
        "a.release(p, a.now)",
        HEALING, "skipped-reservation", "inspect", id="restart-reservation-on-late-clock",
    ),
    pytest.param(
        'case "revoke_ack":\n\t\tif !p.Revoking || !matchesOwner(p, e) {',
        'case "revoke_ack":\n'
        '\t\tif !p.Revoking || p.Owner == "" || p.Owner != e.Node || p.OwnerSession != e.Session {',
        FUZZ, "concurrent-interleaving", "batch", id="ack-stale-epoch",
    ),
])
def test_targeted_mutants_fail(tmp_path, before, after, gate, scenario, op):
    code = REFERENCE_A.read_text(encoding="utf-8")
    assert code.count(before) == 1, before
    candidate = tmp_path / "solution.go"
    candidate.write_text(code.replace(before, after, 1), encoding="utf-8")
    report = grade_design_kernel_task(TASK, candidate)
    frame = _assert_gate_failure(report, gate, scenario, op)
    if gate == FUZZ:
        events, replies = frame["request"]["events"], frame["response"]["replies"]
        assert any(
            event["op"] == "revoke_ack" and reply["accepted"] is True
            for event, reply in zip(events, replies, strict=True)
        ), report
