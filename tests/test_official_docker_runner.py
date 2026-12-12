"""Tests for dual-container official isolated runs (`--contestant-sandbox docker --sandbox docker --require-official`)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from slb.cli import main as cli_main
from slb.runner import ContestantSpec, SuiteRunConfig, run_benchmark_suite
from slb.sandbox import (
    ContestantSandboxConfig,
    SandboxConfig,
    SandboxError,
    build_contestant_docker_run_command,
    check_docker_available,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TASKS_V21 = REPO_ROOT / "examples" / "tasks_v2_1"
TASK_B = TASKS_V21 / "b21_meeting_room_booking_arbiter"
TASK_C = TASKS_V21 / "c21_collab_task_board_service"
TASK_A = TASKS_V21 / "a21_oss_urllib3_stream_decoder_eof"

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


def test_contestant_sandbox_config_hardening_and_secret_redaction(tmp_path: Path, monkeypatch):
    official = ContestantSandboxConfig(mode="docker", image="slb-multilang:2027")
    assert official.is_official_contestant_isolation is True
    assert official.isolation_mode == "official_isolated_docker"

    # Network host, root user, and reserved container mount paths are rejected/downgraded.
    with pytest.raises(SandboxError, match="network_mode"):
        ContestantSandboxConfig(mode="docker", network_mode="host")
    with pytest.raises(SandboxError, match="reserved container path"):
        ContestantSandboxConfig(mode="docker", extra_ro_mounts=((tmp_path, "/workspace/secret"),))

    weak = ContestantSandboxConfig(mode="docker", user="0:0")
    assert weak.is_official_contestant_isolation is False
    assert weak.isolation_mode == "docker_unhardened"

    # Passthrough env secrets MUST use `-e KEY` (never `-e KEY=SECRET` in argv).
    monkeypatch.setenv("SLB_TEST_SECRET_KEY", "super-secret-value-12345")
    exp_d = tmp_path / "exp"
    out_d = tmp_path / "out"
    use_d = tmp_path / "use"
    for d in (exp_d, out_d, use_d):
        d.mkdir()
    cfg = ContestantSandboxConfig(
        mode="docker",
        image="slb-multilang:2027",
        network_mode="none",
        env_passthrough=("SLB_TEST_SECRET_KEY",),
    )
    argv, client_env = build_contestant_docker_run_command(
        cfg,
        ("python3", "-c", "pass"),
        export_dir=exp_d,
        out_dir=out_d,
        usage_dir=use_d,
        container_name="slb-contestant-unitcheck",
    )
    assert "-e" in argv and "SLB_TEST_SECRET_KEY" in argv
    assert all("super-secret-value-12345" not in tok for tok in argv)
    assert client_env["SLB_TEST_SECRET_KEY"] == "super-secret-value-12345"


def test_contestant_extra_mount_rejects_tasks_dir_overlap(tmp_path: Path):
    contestant = ContestantSpec(command_template=("python3", "-c", "pass"), model="m", harness="h")
    cfg = SuiteRunConfig(
        tasks_dir=TASKS_V21,
        out_dir=tmp_path / "out",
        tracks=("B",),
        include_task_ids=(TASK_B.name,),
        sandbox=SandboxConfig(mode="docker", image="slb-multilang:2027"),
        contestant_sandbox=ContestantSandboxConfig(
            mode="docker",
            image="slb-multilang:2027",
            extra_ro_mounts=((TASKS_V21.parent, "/opt/leak"),),
        ),
    )
    with pytest.raises(ValueError, match="must not overlap private tasks_dir"):
        run_benchmark_suite(contestant, cfg)


def test_require_official_rejects_partial_docker_isolation(tmp_path: Path):
    contestant = ContestantSpec(command_template=("python3", "-c", "pass"), model="m", harness="h")
    # Grader docker + contestant local -> still rejected for --require-official
    with pytest.raises(ValueError, match="local_host_runner"):
        run_benchmark_suite(
            contestant,
            SuiteRunConfig(
                tasks_dir=TASKS_V21,
                out_dir=tmp_path / "out1",
                tracks=("B",),
                include_task_ids=(TASK_B.name,),
                sandbox=SandboxConfig(mode="docker", image="slb-multilang:2027"),
                contestant_sandbox=ContestantSandboxConfig(mode="local"),
                require_official=True,
            ),
        )
    # Contestant docker + grader local -> still rejected for --require-official
    with pytest.raises(ValueError, match="BOTH"):
        run_benchmark_suite(
            contestant,
            SuiteRunConfig(
                tasks_dir=TASKS_V21,
                out_dir=tmp_path / "out2",
                tracks=("B",),
                include_task_ids=(TASK_B.name,),
                sandbox=SandboxConfig(mode="local"),
                contestant_sandbox=ContestantSandboxConfig(mode="docker", image="slb-multilang:2027"),
                require_official=True,
            ),
        )


@pytest.mark.skipif(not DOCKER_OK and not REQUIRE_DOCKER, reason=f"Docker daemon unavailable: {DOCKER_INFO}")
@pytest.mark.skipif(not _has_image("slb-multilang:2027") and not REQUIRE_DOCKER, reason="slb-multilang:2027 image not built")
def test_real_dual_docker_official_eligible_end_to_end(tmp_path: Path, capsys):
    """Real dual-container E2E: contestant executes inside hardened Docker (network=none for test)
    and grader executes inside hardened Docker (`slb-multilang:2027`), achieving `official_eligible: true`
    across Track B, Track C, Track A1, and Track A2 with `--require-official` and zero orphan containers."""
    # Stage a tiny read-only fixture harness directory (outside tasks_dir!) in a Docker-shareable
    # staging dir with world-readable perms for container UID 65534.
    import shutil
    import tempfile
    from slb.sandbox import resolve_docker_staging_root

    staging_base = resolve_docker_staging_root(SandboxConfig(mode="docker", image="slb-multilang:2027"))
    fixtures_dir = Path(tempfile.mkdtemp(prefix="slb-official-fixtures-", dir=str(staging_base) if staging_base else None))
    try:
        os.chmod(fixtures_dir, 0o755)
        ref_b = sorted((TASK_B / "references").glob("reference*.py"))[0]
        (fixtures_dir / "sol_b.py").write_bytes(ref_b.read_bytes())
        (fixtures_dir / "sol_c.py").write_bytes((TASK_C / "reference" / "server.py").read_bytes())
        (fixtures_dir / "sol_a2.patch").write_bytes((TASK_A / "ground_truth.patch").read_bytes())

        truth_a1 = json.loads((TASK_A / "a1_ground_truth.json").read_text(encoding="utf-8"))
        sm = truth_a1["state_machine"]
        a1_payload = {
            "scenario_predictions": {
                sid: {
                    "observed_outcome": row["base_outcome"],
                    "violates_contract": row["violates_contract"],
                }
                for sid, row in truth_a1["scenarios"].items()
            },
            "state_carriers": [aliases[0] for aliases in truth_a1["state_carriers"].values()],
            "affected_entrypoints": [aliases[0] for aliases in truth_a1["affected_entrypoints"].values()],
            "reconstructed_state_machine": {
                "entity": sm["entity"],
                "states": sm["required_states"],
                "transitions": sm["required_transitions"],
                "broken_invariant": sm["broken_invariant"],
            },
        }
        (fixtures_dir / "sol_a1.json").write_text(json.dumps(a1_payload), encoding="utf-8")

        # Contestant script verifies container hardening inside the contestant container itself!
        harness_py = fixtures_dir / "container_harness.py"
        harness_py.write_text(
            """
import json, os, pathlib, shutil, sys

assert os.getuid() == 65534, f"Expected uid 65534, got {os.getuid()}"
# Rootfs must be read-only
try:
    open("/slb_escape_test", "w").close()
    raise SystemExit("RO_ROOTFS_BYPASSED")
except OSError:
    pass
# Host tasks_dir must NOT be visible
assert not pathlib.Path("/Users").exists()

track = os.environ["SLB_TRACK"]
out_path = pathlib.Path(os.environ["SLB_OUTPUT_PATH"])
usage_path = pathlib.Path(os.environ["SLB_USAGE_PATH"])
export_dir = pathlib.Path(os.environ["SLB_EXPORT_DIR"])
assert export_dir == pathlib.Path("/workspace/export")
assert (export_dir / "task_public.json").is_file()

mapping = {
    "B": "/opt/fixtures/sol_b.py",
    "C": "/opt/fixtures/sol_c.py",
    "A1": "/opt/fixtures/sol_a1.json",
    "A2": "/opt/fixtures/sol_a2.patch",
}
shutil.copyfile(mapping[track], out_path)
usage_path.write_text(json.dumps({"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}), encoding="utf-8")
""".lstrip(),
            encoding="utf-8",
        )
        for p in fixtures_dir.iterdir():
            os.chmod(p, 0o644)

        out_dir = tmp_path / "official_run"
        rc = cli_main(
            [
                "run",
                "--tasks-dir",
                str(TASKS_V21),
                "--out",
                str(out_dir),
                "--tracks",
                "B",
                "C",
                "A1",
                "A2",
                "--tasks",
                TASK_B.name,
                TASK_C.name,
                TASK_A.name,
                "--profile",
                "functional",
                "--sandbox",
                "docker",
                "--docker-image",
                "slb-multilang:2027",
                "--contestant-sandbox",
                "docker",
                "--contestant-docker-image",
                "slb-multilang:2027",
                "--contestant-network",
                "none",
                "--contestant-mount",
                f"{fixtures_dir}:/opt/fixtures",
                "--require-official",
                "--model",
                "official-container-fixture",
                "--harness",
                "isolated-container-harness",
                "--contestant-cmd",
                json.dumps(["python3", "/opt/fixtures/container_harness.py"]),
                "--quiet",
            ]
        )
        captured = capsys.readouterr()
        assert rc == 0, captured.err
        summary = json.loads(captured.out)
        assert summary["official_eligible"] is True
        assert summary["runner_stats"]["runner_isolation_mode"] == "official_isolated_docker"
        assert summary["total_reports"] == 4
        for track in ("B", "C", "A1", "A2"):
            assert summary["tracks"][track]["full_snapshot"]["micro_avg"] == 1.0
        md = (out_dir / "summary.md").read_text(encoding="utf-8")
        assert "`official_isolated_docker` (`official_eligible=true`)" in md
        assert _list_managed_containers() == []

        # Also verify symlink escape created inside contestant container is blocked fail-closed!
        sym_out = tmp_path / "sym_escape_run"
        sym_harness = fixtures_dir / "symlink_attack.py"
        sym_harness.write_text(
            "import os, pathlib\npathlib.Path(os.environ['SLB_OUTPUT_PATH']).symlink_to('/etc/passwd')\n",
            encoding="utf-8",
        )
        os.chmod(sym_harness, 0o644)
        s_sym = run_benchmark_suite(
            ContestantSpec(command_template=("python3", "/opt/fixtures/symlink_attack.py"), model="m", harness="h"),
            SuiteRunConfig(
                tasks_dir=TASKS_V21,
                out_dir=sym_out,
                tracks=("B",),
                include_task_ids=(TASK_B.name,),
                sandbox=SandboxConfig(mode="docker", image="slb-multilang:2027"),
                contestant_sandbox=ContestantSandboxConfig(
                    mode="docker",
                    image="slb-multilang:2027",
                    network_mode="none",
                    extra_ro_mounts=((fixtures_dir, "/opt/fixtures"),),
                ),
                require_official=True,
            ),
        )
        rep_sym = json.loads((sym_out / "reports" / "B" / f"{TASK_B.name}.report.json").read_text(encoding="utf-8"))
        assert rep_sym["verdict"] == "INVALID"
        assert rep_sym["error_kind"] == "SYMLINK_SUBMISSION_FORBIDDEN"
        assert rep_sym["official_eligible"] is True
        assert s_sym["official_eligible"] is True
        assert _list_managed_containers() == []
    finally:
        shutil.rmtree(fixtures_dir, ignore_errors=True)
