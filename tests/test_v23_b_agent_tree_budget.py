"""Black-box design evidence and public/private package boundary for v2.3 Track B."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from slb.design_kernels import get_design_kernel

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/b23_ts_agent_tree_approval_budget_arbiter"
REFERENCES = ("reference_event_driven.ts", "reference_reconciler_loop.ts")
SAFETY = "gate1_safety"
USABILITY = "gate2_usability"
HEALING = "gate3_self_healing"
FUZZ = "gate4_fuzz_interleaving"


def _cli(*args: str | Path) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "slb.cli", *map(str, args)], cwd=ROOT,
        text=True, capture_output=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


@pytest.mark.parametrize("reference", REFERENCES)
def test_reference_grades_locally(reference: str) -> None:
    report = _cli("grade", "--task", TASK, "--track", "B", "--candidate", TASK / reference)
    assert report["verdict"] == "PASS", report
    assert report["score"] == 1
    assert report["termination_reason"] == "COMPLETED"
    assert report["official_eligible"] is False
    gates = report["stats"]["gates"]
    assert set(gates) == {SAFETY, USABILITY, HEALING, FUZZ}
    assert all(result["passed"] for result in gates.values())
    assert gates[FUZZ]["checks_run"] >= 20
    assert f'SAMPLED({gates[FUZZ]["checks_run"]})' in report["coverage"]


def test_export_is_only_the_public_port(tmp_path: Path) -> None:
    _cli("export", "--task", TASK, "--track", "B", "--out", tmp_path)
    export = tmp_path / TASK.name
    assert {item.name for item in export.iterdir()} == {
        "prompt.md", "contract.ts", "solution.ts", "task_public.json",
    }
    for exported, source in (("prompt.md", "prompt.md"), ("contract.ts", "contract.ts"),
                             ("solution.ts", "solution_starter.ts")):
        assert (export / exported).read_bytes() == (TASK / source).read_bytes()
    public = json.loads((export / "task_public.json").read_text())
    assert public["files"] == {"prompt": "prompt.md", "contract": "contract.ts", "solution": "solution.ts"}
    assert public["language"] == "typescript"
    assert public["tier"] == 3
    assert public["quadrant"] == "business_collab_server"
    assert public["origin_date"] == "2026-11-27"
    assert {"private_anchor", "design_kernel_spec", "gates"}.isdisjoint(public)
    assert 10 <= len((export / "prompt.md").read_text().splitlines()) <= 15


# One mechanism regression at a time, against a reference already proved good.
# Only the edit generator knows TS symbols; the verifier sees only events and host effects.
@pytest.mark.parametrize("old,new,gate,scenario,code", [
    pytest.param(
        "for (const child of nodes[i].children.values()) {",
        "if (i > 0) break; for (const child of nodes[i].children.values()) {",
        SAFETY, "redirect", "ghost_branch", id="orphaned-grandchild",
    ),
    pytest.param(
        "if (job === undefined || alarm === undefined) return;",
        "if (job === undefined || alarm === undefined) {\n"
        "          this.world.respond_approval(event.worker, event.request, event.allow); return;\n"
        "        }",
        SAFETY, "redirect", "stale_approval", id="late-approval-forwarding",
    ),
    pytest.param(
        "this.spent += this.world.stop(effect.worker);",
        "this.world.stop(effect.worker);",
        SAFETY, "budget", "budget_overcommit", id="refunds-spent-credit",
    ),
    pytest.param(
        "if (job === undefined) return;\n        if (event.result === undefined",
        "if (job === undefined) {\n"
        "          const previous = this.lineage.get(event.worker);\n"
        "          if (previous && event.result !== undefined) previous.goal.results.push(event.result);\n"
        "          return;\n"
        "        }\n        if (event.result === undefined",
        SAFETY, "replays", "stale_result", id="duplicate-completion-pollution",
    ),
    pytest.param(
        "return this.live.size < this.world.slots &&",
        "return this.live.size < 1 &&",
        USABILITY, "independent_goals", "admission_stalled", id="global-serialization",
    ),
    pytest.param(
        "if (!this.impossible(job) && !this.fits(job)) this.reclaim(job);",
        "// Never reclaim any suspended work, even for an urgent user.",
        USABILITY, "urgent", "admission_stalled", id="no-priority-reclamation",
    ),
    pytest.param(
        "const SILENCE_LEASE = 50;", "const SILENCE_LEASE = 10000;",
        HEALING, "silence", "silent_worker_retained", id="no-silence-reaping",
    ),
    pytest.param(
        "const APPROVAL_LEASE = 70;", "const APPROVAL_LEASE = 10000;",
        HEALING, "ignored_approval", "ignored_approval_retained", id="unbounded-human-wait",
    ),
    pytest.param(
        "const APPROVAL_LEASE = 70;", "const APPROVAL_LEASE = 2;",
        USABILITY, "human_round_trip", "healthy_worker_stopped", id="kills-normal-slow-approval",
    ),
])
def test_mechanism_regression_is_caught(
    tmp_path: Path, old: str, new: str, gate: str, scenario: str, code: str,
) -> None:
    baseline = (TASK / REFERENCES[0]).read_text()
    assert baseline.count(old) == 1, "mutation anchor drifted"
    for name in ("harness.ts", "contract.ts"):
        shutil.copyfile(TASK / name, tmp_path / name)
    (tmp_path / "solution.ts").write_text(baseline.replace(old, new))
    result = get_design_kernel("ts_agent_tree_budget").evaluate_workspace(tmp_path, seed=20261124)[gate]
    assert result["passed"] is False, result
    assert (result["counterexample"]["scenario"], result["counterexample"]["code"]) == (scenario, code), result
