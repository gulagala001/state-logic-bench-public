"""Real Docker grader coverage on frozen reference artifacts, not model runs."""

import os
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from slb.sandbox import (
    SandboxConfig,
    build_docker_client_env,
    build_docker_run_command,
    check_docker_available,
    resolve_docker_staging_root,
)
from slb.track_a.a2_grader import _run_test_suite_bounded
from slb.v2.track_a_paired import grade_paired_a2
from slb.v2.track_b_kernel import grade_design_kernel_task
from slb.v2.track_c_http import grade_http_service_task
from slb.v2.track_c_program import grade_program_service_task

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture(scope="module")
def sandbox():
    cfg = SandboxConfig(mode="docker", image="slb-multilang:2027")
    ok, detail = check_docker_available(cfg)
    if ok:
        image = subprocess.run(
            [cfg.docker_bin, "image", "inspect", cfg.image],
            env=build_docker_client_env(), capture_output=True, text=True, timeout=10,
        )
        ok, detail = image.returncode == 0, image.stderr.strip()
    if not ok:
        message = f"Real Docker sandbox unavailable: {detail}"
        if os.environ.get("SLB_REQUIRE_DOCKER_E2E") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return cfg


def _assert_official_pass(report):
    assert report["verdict"] == "PASS", report
    assert report["isolation_mode"] == "official_isolated_docker", report
    assert report["official_eligible"] is True, report


def _task(task_id):
    cohort = "tasks_v2_1" if task_id.startswith(("a21_", "b21_", "c21_")) else "tasks_v2_2"
    return EXAMPLES / cohort / task_id


def test_official_image_toolchains_and_isolation(sandbox):
    cmd = build_docker_run_command(sandbox, ("sh", "-ec", """
        test "$(id -u):$(id -g)" = 65534:65534
        test "$(ls /sys/class/net)" = lo
        test "$HOME" = /tmp
        test "$GOCACHE" = /tmp/go-cache
        test "$GOPATH" = /tmp/go
        awk '$2 == "/" && $4 ~ /(^|,)ro(,|$)/ {ok=1} END {exit !ok}' /proc/mounts
        grep -q '^NoNewPrivs:[[:space:]]*1$' /proc/self/status
        grep -q '^CapEff:[[:space:]]*0000000000000000$' /proc/self/status
        touch /tmp/writable
        python3 --version
        node --version
        node --input-type=module-typescript -e 'const n: number = 2; if (n !== 2) process.exit(1)'
        go version
        rustc --version
        cargo --version
        python3 -c 'import _ctypes, bz2, curses, dbm.gnu, lzma, readline, sqlite3, ssl; import pytest, hypothesis, anyio, attrs, tenacity, tzlocal, sqlalchemy'
    """))
    res = subprocess.run(cmd, env=build_docker_client_env(), capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res
    for version in ("Python 3.12.", "v24.", "go1.26.", "rustc ", "cargo "):
        assert version in res.stdout, res.stdout


@pytest.mark.parametrize(("task_id", "candidate"), [
    pytest.param("b21_ci_pipeline_concurrency_engine", "references/reference_event_scheduler.py", id="python"),
    pytest.param("b22_ts_collab_undo_sync_engine", "references/reference_op_log.ts", id="typescript"),
    pytest.param("b22_go_graceful_worker_drain_controller", "references/reference_a.go", id="go"),
    pytest.param("b22_rs_segmented_log_compactor", "references/reference_epoch_gc.rs", id="rust"),
])
def test_track_b(sandbox, task_id, candidate):
    task = _task(task_id)
    _assert_official_pass(grade_design_kernel_task(task, task / candidate, sandbox=sandbox))


@pytest.mark.parametrize(("task_id", "profile"), [
    pytest.param("c22_ts_offline_notes_sync_cli", "functional", id="typescript"),
    pytest.param("c22_go_fenced_cron_supervisor", "functional", id="go"),
    pytest.param("c22_rs_content_snapshot_cli", "crash_recovery", id="rust-recovery"),
])
def test_track_c_cli_daemon(sandbox, task_id, profile):
    task = _task(task_id)
    _assert_official_pass(grade_program_service_task(task, task / "reference", profile=profile, sandbox=sandbox))


@pytest.mark.parametrize("profile", ["functional", "concurrent", "crash_recovery"])
def test_track_c_http_loopback(sandbox, profile):
    task = _task("c21_notification_inbox_service")
    _assert_official_pass(
        grade_http_service_task(task, task / "reference/server.py", profile=profile, sandbox=sandbox),
    )


@pytest.mark.parametrize("task_id", [
    pytest.param("a21_oss_anyio_memory_stream_close_wakeup", id="python"),
    pytest.param("a22_oss_undici_cache_batch_rollback", id="node-junit"),
    pytest.param("a22_oss_chi_wrap_writer_readfrom_status", id="go"),
    pytest.param("a22_oss_bytes_chain_chunks_vectored", id="rust"),
])
def test_track_a2(sandbox, task_id):
    task = _task(task_id)
    _assert_official_pass(grade_paired_a2(task, task / "ground_truth.patch", sandbox=sandbox))


def test_track_a2_typescript_junit(sandbox):
    # Frozen Node paired tasks use JavaScript; also require a genuine .ts test
    # with native type stripping and verify that an explicitly skipped case fails.
    with tempfile.TemporaryDirectory(dir=resolve_docker_staging_root(sandbox)) as tmp:
        workspace = Path(tmp)
        (workspace / "probe.test.ts").write_text(
            'import test from "node:test";\n'
            'import assert from "node:assert/strict";\n'
            'test("strip_types", () => { const value: number = 42; assert.equal(value, 42); });\n'
            'test.skip("skip_me", () => {});\n',
            encoding="utf-8",
        )
        for case, passed in (("strip_types", True), ("skip_me", False)):
            result = _run_test_suite_bounded(
                workspace, ["node", "--test"], [f"probe.test.ts::{case}"],
                test_deadline_seconds=15, checker_deadline=time.monotonic() + 30, sandbox_cfg=sandbox,
            )
            assert (result[0] == "PASS") is passed, result
            if not passed:
                assert result[0] == "RUNNER_INCOMPLETE", result
