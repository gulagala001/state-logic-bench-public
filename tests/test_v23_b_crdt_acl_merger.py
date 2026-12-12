"""Two architectural witnesses, independent broken mechanisms, and export hygiene."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from slb.design_kernels import get_design_kernel
from slb.design_kernels.ts_crdt_acl_merger import _cases, _run_gate

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/b23_ts_crdt_acl_offline_branch_merger"
REFERENCES = ("reference_position_snapshots.ts", "reference_anchor_journal.ts")
KERNEL = "ts_crdt_acl_merger"
SEED = 20261124
SAFETY = "gate1_safety"
USABILITY = "gate2_usability"
HEALING = "gate3_self_healing"
FUZZ = "gate4_fuzz_interleaving"


def _cli(*args: str | Path) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "slb.cli", *map(str, args)], cwd=ROOT,
        text=True, capture_output=True, timeout=75, check=False,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


@pytest.mark.parametrize("reference", REFERENCES)
def test_reference_passes_all_gates(reference: str) -> None:
    assert get_design_kernel(KERNEL).name == KERNEL
    report = _cli("grade", "--task", TASK, "--track", "B", "--candidate", TASK / reference)
    assert (report["verdict"], report["score"], report["termination_reason"]) == ("PASS", 1, "COMPLETED"), report
    assert report["official_eligible"] is False
    gates = report["stats"]["gates"]
    assert set(gates) == {SAFETY, USABILITY, HEALING, FUZZ}
    assert all(gate["passed"] for gate in gates.values()), gates
    assert gates[FUZZ]["checks_run"] >= 20
    assert report["coverage"] == [f'SAMPLED({gates[FUZZ]["checks_run"]})']


def test_export_is_only_the_public_port(tmp_path: Path) -> None:
    _cli("export", "--task", TASK, "--track", "B", "--out", tmp_path)
    export = tmp_path / TASK.name
    assert {path.name for path in export.iterdir()} == {
        "prompt.md", "contract.ts", "solution.ts", "task_public.json",
    }
    for public, source in (("prompt.md", "prompt.md"), ("contract.ts", "contract.ts"),
                           ("solution.ts", "solution_starter.ts")):
        assert (export / public).read_bytes() == (TASK / source).read_bytes()
    meta = json.loads((export / "task_public.json").read_text())
    assert meta["files"] == {"prompt": "prompt.md", "contract": "contract.ts", "solution": "solution.ts"}
    assert (meta["language"], meta["quadrant"], meta["tier"], meta["origin_date"]) == (
        "typescript", "client_interaction", 3, "2026-11-27",
    )
    assert {"design_kernel_spec", "private_anchor", "gates", "sources"}.isdisjoint(meta)
    prompt = (export / "prompt.md").read_text()
    assert 10 <= len(prompt.splitlines()) <= 14
    assert not re.search(r"vector clock|crdt|lamport|epoch|github\.com|https?://", prompt, re.IGNORECASE)


# Each regression changes one mechanism in a known-good implementation. Run
# the corresponding complete deterministic gate, or the actual sampled gate
# for a rebase mutant; the oracle only sees the physical port.
@pytest.mark.parametrize("reference,old,new,gate,scenario,code", [
    pytest.param(
        0, 'this.acl.get(event.by)?.role === "Owner"', 'this.acl.has(event.by)',
        SAFETY, "access_authority", "non_owner_changed_access", id="non-owner-grants-access",
    ),
    pytest.param(
        0, 'writes(grant.role) && msg.seal === grant.seal', 'writes(grant.role)',
        SAFETY, "write_cut", "old_grant_replayed", id="current-role-only-for-uploads",
    ),
    pytest.param(
        1, 'if (ticket !== permit.ticket || this.accepted.has(change.id)) continue;',
        'if (("edit" in change && ticket !== permit.ticket) || this.accepted.has(change.id)) continue;',
        SAFETY, "late_redo", "old_redo_replayed", id="redo-bypasses-grant-fence",
    ),
    pytest.param(
        0, 'const snapshot = grant.role === "Revoked" ? undefined : {', 'const snapshot = {',
        SAFETY, "access_authority", "revoked_read_leak", id="read-after-revocation",
    ),
    pytest.param(
        0, 'if (accepted.has(effect.id)) continue;', 'if ("edit" in effect && accepted.has(effect.id)) continue;',
        SAFETY, "replayed_history", "duplicate_history_mutated_document", id="redo-reversed-by-replayed-undo",
    ),
    pytest.param(
        0, 'for (const l of this.local) if (l.seal !== seal) l.quarantined = true;',
        'this.local = this.local.filter(l => !("edit" in l.effect) || l.seal === seal); '
        'for (const l of this.local) if (l.seal !== seal) l.quarantined = true;',
        SAFETY, "write_cut", "private_branch_lost", id="discards-offline-fork-on-access-change",
    ),
    pytest.param(
        0, 'const cut = row.slice(event.from, event.to).filter(a => !canUse || canUse.has(a.id)).map(a => a.id);',
        'const cut = row.filter(a => !canUse || canUse.has(a.id)).map(a => a.id);',
        USABILITY, "overlapping_splices", "offline_edit_hidden", id="block-replacement-instead-of-range",
    ),
    pytest.param(
        1, 'if (enabled && !erased.has(item.id)) row.push(item);',
        'if (!enabled) continue; if (!erased.has(item.id)) row.push(item);',
        USABILITY, "undo_keeps_dependent_insert", "undo_clobbered_collaborator", id="undo-prunes-other-users-insertions",
    ),
    pytest.param(
        0, 'for (const member of this.acl.keys()) this.advertise(member);',
        '// Wait for the browser to poll before distributing any updates.',
        HEALING, "one_way_recovery", "one_way_read_stalled", id="requires-working-uplink-to-download",
    ),
    pytest.param(
        0, 'if (msg.serial < this.latest) return;', '// Apply stale snapshots as if they were current.',
        HEALING, "stale_downlink", "stale_downlink_rolled_back", id="out-of-order-snapshot-rolls-back",
    ),
    pytest.param(
        1, 'if (publicChange !== localChange) this.localForm.set(localChange.id, localChange);',
        '// Forget local placement once the public form is accepted.',
        FUZZ, "interleave", "private_rebase_misplaced", id="ack-overwrites-private-rebase",
    ),
])
def test_regression_has_expected_counterexample(
    tmp_path: Path, reference: int, old: str, new: str, gate: str, scenario: str, code: str,
) -> None:
    baseline = (TASK / REFERENCES[reference]).read_text()
    assert baseline.count(old) == 1, "mutation anchor drifted"
    for path in ("harness.ts", "contract.ts"):
        shutil.copyfile(TASK / path, tmp_path / path)
    (tmp_path / "solution.ts").write_text(baseline.replace(old, new))
    result = _run_gate(tmp_path, _cases(SEED)[gate])
    assert result["passed"] is False, result
    counterexample = result["counterexample"]
    assert (counterexample["scenario"], counterexample["code"]) == (scenario, code), result
