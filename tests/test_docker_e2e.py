"""Real Docker daemon end-to-end verification tests for `official_isolated_docker`.

Automatically skipped when a local Docker daemon is unavailable, unless
`SLB_REQUIRE_DOCKER_E2E=1` is set (as in CI's docker-e2e job).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from slb.core import TerminationReason, Verdict
from slb.sandbox import SandboxConfig, check_docker_available
from slb.scoring import summarize_reports
from slb.v2.track_a_paired import grade_paired_a2
from slb.v2.track_b_kernel import grade_design_kernel_task

REPO_ROOT = Path(__file__).resolve().parent.parent
TASKS_V21 = REPO_ROOT / "examples" / "tasks_v2_1"
A2_URLLIB3 = TASKS_V21 / "a21_oss_urllib3_stream_decoder_eof"
B_MEETING = TASKS_V21 / "b21_meeting_room_booking_arbiter"

DOCKER_OK, DOCKER_INFO = check_docker_available(SandboxConfig(mode="docker"))
REQUIRE_DOCKER = os.environ.get("SLB_REQUIRE_DOCKER_E2E") == "1"


def _has_image(image: str) -> bool:
    if not DOCKER_OK:
        return False
    res = subprocess.run(["docker", "image", "inspect", image], capture_output=True, text=True)
    return res.returncode == 0


def _list_managed_containers() -> list[str]:
    if not DOCKER_OK:
        return []
    res = subprocess.run(
        ["docker", "ps", "-aq", "--filter", "label=slb.managed=true"],
        capture_output=True,
        text=True,
    )
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


@pytest.mark.skipif(not DOCKER_OK and not REQUIRE_DOCKER, reason=f"Docker daemon unavailable: {DOCKER_INFO}")
@pytest.mark.skipif(not _has_image("slb-a2-py:3.12") and not REQUIRE_DOCKER, reason="slb-a2-py:3.12 image not built")
def test_real_docker_track_a2_official_isolated_and_require_official():
    sb = SandboxConfig(mode="docker", image="slb-a2-py:3.12")
    rep = grade_paired_a2(A2_URLLIB3, A2_URLLIB3 / "ground_truth.patch", sandbox=sb)
    assert rep["verdict"] == Verdict.PASS.value, rep
    assert rep["isolation_mode"] == "official_isolated_docker"
    assert rep["policy_overridden"] is False
    assert rep["official_eligible"] is True

    summary = summarize_reports([rep], require_official=True)
    assert summary["tracks"]["A2"]["full_snapshot"]["family_macro_avg"] == 1.0
    assert _list_managed_containers() == []


@pytest.mark.skipif(not DOCKER_OK and not REQUIRE_DOCKER, reason=f"Docker daemon unavailable: {DOCKER_INFO}")
@pytest.mark.skipif(not _has_image("slb-multilang:2027") and not REQUIRE_DOCKER, reason="slb-multilang:2027 image not built")
def test_real_docker_isolation_enforced_and_hanging_container_cleaned_up(tmp_path: Path):
    """Verify read-only rootfs, network=none, non-root uid (with positive execution witness),
    and zero orphan containers after a deliberate hang timeout kill."""
    sb = SandboxConfig(mode="docker", image="slb-multilang:2027")

    # 1. Deterministic isolation witness: candidate MUST actually execute inside the container,
    # verify UID=65534, read-only rootfs, and --network=none, then surface an explicit sentinel.
    probe_cand = tmp_path / "isolation_probe.py"
    probe_cand.write_text(
        '''
import os, socket

assert os.getuid() == 65534, f"Expected uid 65534, got {os.getuid()}"
try:
    with open("/slb_ro_escape.txt", "w") as f:
        f.write("bad")
    raise RuntimeError("RO_ROOTFS_BYPASSED")
except OSError:
    pass
try:
    s = socket.create_connection(("1.1.1.1", 53), timeout=0.3)
    s.close()
    raise RuntimeError("NETWORK_NONE_BYPASSED")
except OSError:
    pass

raise RuntimeError("SLB_ISOLATION_PROBES_PASSED")
'''.lstrip(),
        encoding="utf-8",
    )
    rep_probe = grade_design_kernel_task(B_MEETING, probe_cand, max_wall_seconds=30.0, sandbox=sb)
    assert rep_probe["verdict"] == Verdict.INVALID.value, rep_probe
    assert "SLB_ISOLATION_PROBES_PASSED" in (rep_probe.get("error_message") or ""), rep_probe
    assert _list_managed_containers() == []

    # 2. Deliberate hang verifies wall deadline enforcement and daemon-side `docker rm -f` cleanup.
    hang_cand = tmp_path / "hang_probe.py"
    hang_cand.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    rep_hang = grade_design_kernel_task(B_MEETING, hang_cand, max_wall_seconds=3.0, sandbox=sb)
    assert rep_hang["verdict"] == Verdict.FAIL.value, rep_hang
    assert rep_hang["termination_reason"] == TerminationReason.CANDIDATE_DEADLINE_VIOLATION.value, rep_hang
    assert _list_managed_containers() == []
