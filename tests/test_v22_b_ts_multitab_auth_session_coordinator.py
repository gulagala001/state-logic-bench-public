"""Offline export, positive references, and negative-policy calibration."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import grade_design_kernel_task

ID = "b22_ts_multitab_auth_session_coordinator"
TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2" / ID
LEASE = TASK / "references/reference_lease_leader.ts"
EPOCH = TASK / "references/reference_epoch_arbiter.ts"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)
PUBLIC = {
    "task_format": "v2_design_kernel",
    "track": "B",
    "language": "typescript",
    "task_id": ID,
    "origin_date": "2026-11-26",
    "family": "ts_multitab_auth_session_coordinator",
    "tier": 3,
    "quadrant": "client_interaction",
    "max_wall_seconds": 45.0,
    "files": {"prompt": "prompt.md", "contract": "contract.ts", "solution": "solution.ts"},
}


def _cli(*args):
    result = subprocess.run(
        [str(Path(sys.executable).with_name("slb")), *map(str, args)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def _assert_local(report):
    assert report["task_id"] == ID, report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert report["official_eligible"] is False, report


def _assert_pass(report):
    _assert_local(report)
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "PASS", "COMPLETED", 1,
    ), report
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for gate in gates.values():
        assert gate["checks_run"] > 0
        assert gate == {
            "passed": True, "checks_run": gate["checks_run"], "failure": None, "counterexample": None,
        }
    assert gates[FUZZ]["checks_run"] >= 20
    assert report["coverage"] == [f"SAMPLED({gates[FUZZ]['checks_run']})"]


def test_epoch_reference_passes_with_seeded_interleavings():
    seed = 86237
    report = grade_design_kernel_task(TASK, EPOCH, seed=seed)
    _assert_pass(report)
    assert report["stats"]["seed"] == seed


def test_cli_export_has_only_public_files_and_lease_reference_passes(tmp_path):
    exported = _cli("export", "--task", TASK, "--out", tmp_path)
    workspace = tmp_path / ID
    assert exported == {**PUBLIC, "export_dir": str(workspace.resolve())}
    assert {path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*")} == {
        ID, f"{ID}/prompt.md", f"{ID}/contract.ts", f"{ID}/solution.ts", f"{ID}/task_public.json",
    }
    assert json.loads((workspace / "task_public.json").read_text(encoding="utf-8")) == PUBLIC
    for public, source in (("prompt.md", "prompt.md"), ("contract.ts", "contract.ts"),
                           ("solution.ts", "solution_starter.ts")):
        assert (workspace / public).read_bytes() == (TASK / source).read_bytes()
    assert 10 <= len((workspace / "prompt.md").read_text(encoding="utf-8").splitlines()) <= 18
    assert len((workspace / "contract.ts").read_text(encoding="utf-8").splitlines()) <= 30

    (workspace / "solution.ts").write_bytes(LEASE.read_bytes())
    saved = tmp_path / "report.json"
    report = _cli("grade", "--task", TASK, "--candidate", workspace, "--out", saved, "--fail-on-non-pass")
    _assert_pass(report)
    assert json.loads(saved.read_text(encoding="utf-8")) == report


def _assert_failure(report):
    _assert_local(report)
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        "FAIL", "COUNTEREXAMPLE_FOUND", 0,
    ), report
    assert report["error_kind"] == "GATE_FAILED", report


def _assert_counterexample(report, gate, scenario, message):
    result = report["stats"]["gates"][gate]
    assert result["passed"] is False, report
    assert message in result["failure"], report
    witness = result["counterexample"]
    assert witness["scenario"] == scenario, report
    assert witness["trace"] and witness["expected"] != witness["observed"], report
    return witness


def test_starter_fails_safety_and_usability():
    report = grade_design_kernel_task(TASK, TASK / "solution_starter.ts")
    _assert_failure(report)
    for gate, scenario in ((SAFETY, "single-use-rotation"), (USABILITY, "queued-requests")):
        _assert_counterexample(report, gate, scenario, "tab did not converge to browser sign-in status")


_CLAIM_GUARD = "if (state.claim && this.world.now < state.claim.until) return null;"


@pytest.mark.parametrize(("reference", "before", "after", "gate", "scenario", "reason"), [
    pytest.param(
        LEASE, _CLAIM_GUARD,
        "if (state.claim && state.claim.owner === this.world.self && this.world.now < state.claim.until) return null;",
        SAFETY, "single-use-rotation", "overlapping refresh attempts", id="per-tab-refresh",
    ),
    pytest.param(
        EPOCH, "if (!prior?.signedIn || prior.family !== attempt.family) break;",
        "if (!prior || prior.family !== attempt.family) break;",
        SAFETY, "logout-fence", "tab published a stale session status", id="late-refresh-resurrection",
    ),
    pytest.param(
        LEASE, _CLAIM_GUARD,
        "if (state.claim && (this.world.now < state.claim.until || state.claim.owner !== this.world.self)) return null;",
        HEALING, "closed-leader", "online tab did not take over", id="stuck-leader",
    ),
    pytest.param(
        EPOCH, "`operation:${launch.revision}`", "`operation:${launch.ticket}`",
        HEALING, "closed-leader", "retry used another operation", id="retry-loses-issuer-receipt",
    ),
    pytest.param(
        LEASE, "if (state.family) this.pending.set(event.id, { family: state.family.id, sent: null });",
        "if (state.family && state.family.recovery === null) this.pending.set(event.id, { family: state.family.id, sent: null });",
        USABILITY, "queued-requests", "request was rejected too early", id="drop-queued-request",
    ),
])
def test_policy_errors_are_counterexamples(tmp_path, reference, before, after, gate, scenario, reason):
    # Mutate one semantic branch. Syntax/load errors are not accepted as evidence.
    source = reference.read_text(encoding="utf-8")
    assert source.count(before) == 1, before
    candidate = tmp_path / "solution.ts"
    candidate.write_text(source.replace(before, after), encoding="utf-8")
    report = grade_design_kernel_task(TASK, candidate)
    _assert_failure(report)
    _assert_counterexample(report, gate, scenario, reason)
