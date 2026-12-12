"""Tests for containerized sandbox hardening (`slb.sandbox`) and resumable suite runner (`slb.runner` / `slb run`)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from slb.cli import main as cli_main
from slb.core import TerminationReason, Verdict
from slb.runner import ContestantSpec, SuiteRunConfig, _run_contestant_process, run_benchmark_suite
from slb.sandbox import (
    SandboxConfig,
    SandboxError,
    build_docker_run_command,
    wrap_a2_test_command_in_docker,
    wrap_track_c_candidate_in_docker,
)
from slb.scoring import summarize_reports
from slb.v2 import track_b_kernel
from slb.v2.track_a_paired import grade_paired_a2
from slb.v2.track_b_kernel import grade_design_kernel_task

REPO_ROOT = Path(__file__).resolve().parent.parent
TASKS_ROOT = REPO_ROOT / "examples" / "tasks_v2_1"
SNAP_PATH = REPO_ROOT / "examples" / "snapshots" / "v2026.12.0.public.json"
TASK_B1 = TASKS_ROOT / "b21_meeting_room_booking_arbiter"
TASK_B2 = TASKS_ROOT / "b21_edge_cache_revalidation_engine"
TASK_B3 = TASKS_ROOT / "b21_agent_subagent_orchestration"
A2_URLLIB3_TASK = TASKS_ROOT / "a21_oss_urllib3_stream_decoder_eof"


def _first_reference(task_dir: Path) -> Path:
    refs = sorted((task_dir / "references").glob("reference*.py"))
    assert refs, f"No reference found under {task_dir}"
    return refs[0]


# ---- Sandbox Tests ----


def test_sandbox_config_hardening_and_rejection():
    local_sb = SandboxConfig(mode="local")
    assert local_sb.isolation_mode == "trusted_local_subprocess"
    assert local_sb.is_official_isolation is False

    official_sb = SandboxConfig(mode="docker")
    assert official_sb.isolation_mode == "official_isolated_docker"
    assert official_sb.is_official_isolation is True

    for kwargs in (
        {"network_none": False},
        {"read_only_root": False},
        {"drop_all_caps": False},
        {"no_new_privileges": False},
        {"user": "0:0"},
        {"user": "root"},
    ):
        weak = SandboxConfig(mode="docker", **kwargs)
        assert weak.isolation_mode == "docker_unhardened"
        assert weak.is_official_isolation is False

    with pytest.raises(SandboxError):
        SandboxConfig(mode="docker", image="--privileged")
    with pytest.raises(SandboxError):
        SandboxConfig(mode="docker", memory_mb=16)
    with pytest.raises(SandboxError):
        SandboxConfig(mode="docker", cpus=0.0)
    with pytest.raises(SandboxError):
        SandboxConfig(mode="invalid")


def test_docker_mount_validation_and_single_file_track_c_wrapping(tmp_path: Path):
    cfg = SandboxConfig(mode="docker")
    cand = tmp_path / "cand.py"
    cand.write_text("print('hi')\n", encoding="utf-8")

    sym = tmp_path / "link.py"
    sym.symlink_to(cand)
    with pytest.raises(SandboxError, match="symlink"):
        wrap_track_c_candidate_in_docker(sym, cfg, profile="sequential")

    with pytest.raises(SandboxError, match="crash_recovery"):
        wrap_track_c_candidate_in_docker(cand, cfg, profile="crash_recovery")

    argv = wrap_track_c_candidate_in_docker(cand, cfg, profile="sequential")
    assert "--network=none" in argv
    assert "--read-only" in argv
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges:true" in argv
    assert "-i" in argv
    mount_val = argv[argv.index("--mount") + 1]
    assert f"src={cand.resolve()}" in mount_val
    assert "dst=/candidate/cand.py,readonly" in mount_val
    assert argv[-3:] == ("python3", "-u", "/candidate/cand.py")

    bad_dir = tmp_path / "a,b"
    bad_dir.mkdir()
    bad_file = bad_dir / "x.py"
    bad_file.write_text("pass\n", encoding="utf-8")
    with pytest.raises(SandboxError, match="unsafe delimiter"):
        build_docker_run_command(cfg, ("python3",), mounts=((bad_file, "/candidate/x.py", True),))

    with pytest.raises(SandboxError, match="Invalid container mount"):
        build_docker_run_command(cfg, ("python3",), mounts=((cand, "/candidate/../etc/passwd", True),))

    ws = tmp_path / "ws"
    ws.mkdir()
    jdir = tmp_path / "junit"
    jdir.mkdir()
    a2_argv = wrap_a2_test_command_in_docker(ws, jdir, ("python3", "-m", "pytest"), cfg)
    mounts = [a2_argv[i + 1] for i, tok in enumerate(a2_argv) if tok == "--mount"]
    assert any("dst=/workspace,readonly" in m for m in mounts)
    assert any("dst=/slb_junit" in m and "readonly" not in m for m in mounts)


def test_docker_sandbox_never_silently_falls_back_to_local(tmp_path: Path):
    missing_docker = SandboxConfig(mode="docker", docker_bin="nonexistent_slb_docker_binary_xyz")

    rep_b = grade_design_kernel_task(TASK_B1, _first_reference(TASK_B1), sandbox=missing_docker)
    assert rep_b["verdict"] == Verdict.INCONCLUSIVE.value
    assert rep_b["termination_reason"] == TerminationReason.INFRA_ERROR.value
    assert rep_b["error_kind"] in ("SANDBOX_UNAVAILABLE", "KERNEL_WORKER_ERROR")
    assert rep_b["official_eligible"] is False

    rep_a2 = grade_paired_a2(
        A2_URLLIB3_TASK,
        A2_URLLIB3_TASK / "ground_truth.patch",
        sandbox=missing_docker,
    )
    assert rep_a2["verdict"] == Verdict.INCONCLUSIVE.value
    assert rep_a2["termination_reason"] == TerminationReason.INFRA_ERROR.value
    assert rep_a2["error_kind"] == "SANDBOX_UNAVAILABLE"
    assert rep_a2["official_eligible"] is False


def test_official_isolated_docker_shim_passes_a2_and_require_official(tmp_path: Path):
    """End-to-end verification using a strict shim mimicking `docker info`, `docker run`, and `docker rm -f`."""
    rm_log = tmp_path / "rm_calls.log"
    shim = tmp_path / "fake_docker.py"
    shim.write_text(
        f"""#!{sys.executable}
import os, subprocess, sys
args = sys.argv[1:]
if args and args[0] == "info":
    print("27.0.0-shim")
    sys.exit(0)
if args and args[0] == "rm":
    with open({str(rm_log)!r}, "a", encoding="utf-8") as fh:
        fh.write(" ".join(args) + "\\n")
    sys.exit(0)
assert args and args[0] == "run"
assert "--network=none" in args
assert "--read-only" in args
assert "--cap-drop=ALL" in args
assert "--name" in args
assert "--label" in args
mounts = {{}}
i = 1
while i < len(args):
    if args[i] == "--mount":
        parts = dict(kv.split("=", 1) for kv in args[i + 1].split(",") if "=" in kv)
        mounts[parts["dst"]] = parts["src"]
        i += 2
    elif args[i] in ("--tmpfs", "--user", "--workdir", "-e", "--name", "--label"):
        i += 2
    elif args[i].startswith("-"):
        i += 1
    else:
        inner = args[i + 1:]
        break
ws_host = mounts["/workspace"]
junit_host = mounts["/slb_junit"]
rewritten = []
for tok in inner:
    if tok == "python3":
        rewritten.append({sys.executable!r})
    elif tok.startswith("--junitxml=/slb_junit/"):
        rewritten.append("--junitxml=" + os.path.join(junit_host, tok.split("/slb_junit/", 1)[1]))
    else:
        rewritten.append(tok)
env = dict(os.environ)
env["PYTHONPATH"] = os.path.join(ws_host, "src") + os.pathsep + ws_host
rc = subprocess.run(rewritten, cwd=ws_host, env=env).returncode
sys.exit(rc)
""",
        encoding="utf-8",
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)

    sb = SandboxConfig(mode="docker", docker_bin=str(shim))
    rep = grade_paired_a2(A2_URLLIB3_TASK, A2_URLLIB3_TASK / "ground_truth.patch", sandbox=sb)
    assert rep["verdict"] == Verdict.PASS.value, rep
    assert rep["isolation_mode"] == "official_isolated_docker"
    assert rep["official_eligible"] is True
    rm_lines = rm_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(rm_lines) >= 2 and all(line.startswith("rm -f slb-a2-") for line in rm_lines)

    summ = summarize_reports([rep], require_official=True)
    assert summ["tracks"]["A2"]["full_snapshot"]["family_macro_avg"] == 1.0


# ---- Runner Tests ----


def test_runner_resumable_cache_retry_infra_and_timeout(tmp_path: Path):
    """Verify decoupled runner: leak-free export, content-digest cache, --retry-infra, and wall timeout."""
    state_file = tmp_path / "flaky_once.flag"
    harness_script = tmp_path / "mock_harness.py"
    harness_script.write_text(
        f"""#!{sys.executable}
import os, pathlib, shutil, sys

export_dir = pathlib.Path(sys.argv[1])
output_path = pathlib.Path(sys.argv[2])
task_id = os.environ["SLB_TASK_ID"]

assert not (export_dir / "references").exists(), "LEAK DETECTED"
assert (export_dir / "prompt.md").is_file(), "Track B prompt.md missing"

if task_id == {TASK_B3.name!r}:
    flag = pathlib.Path({str(state_file)!r})
    if not flag.exists():
        flag.write_text("failed_once", encoding="utf-8")
        print("Simulated HTTP 429 rate limit", file=sys.stderr)
        sys.exit(7)

if task_id == {TASK_B2.name!r}:
    shutil.copy(export_dir / "solution.py", output_path)
    sys.exit(0)

refs = sorted((pathlib.Path({str(TASKS_ROOT)!r}) / task_id / "references").glob("reference*.py"))
shutil.copy(refs[0], output_path)
""",
        encoding="utf-8",
    )
    harness_script.chmod(harness_script.stat().st_mode | stat.S_IXUSR)

    out_dir = tmp_path / "run_out"
    contestant = ContestantSpec(
        command_template=(sys.executable, str(harness_script), "{export_dir}", "{output_path}"),
        model="mock-model-v1",
        harness="mock-harness",
        version="1.0",
        knowledge_cutoff="2026-11-25",
    )
    cfg = SuiteRunConfig(
        tasks_dir=TASKS_ROOT,
        out_dir=out_dir,
        tracks=("B",),
        include_task_ids=(TASK_B1.name, TASK_B2.name, TASK_B3.name),
    )

    s1 = run_benchmark_suite(contestant, cfg)
    assert s1["runner_stats"]["executed_items"] == 3
    assert s1["runner_stats"]["cache_hits"] == 0
    vc1 = s1["tracks"]["B"]["full_snapshot"]["verdict_counts"]
    assert vc1 == {"PASS": 1, "FAIL": 1, "INVALID": 0, "INCONCLUSIVE": 1}
    assert (out_dir / "summary.json").is_file()
    assert (out_dir / "summary.md").is_file()

    s2 = run_benchmark_suite(contestant, cfg)
    assert s2["runner_stats"]["executed_items"] == 0
    assert s2["runner_stats"]["cache_hits"] == 3

    cfg_retry = SuiteRunConfig(
        tasks_dir=TASKS_ROOT,
        out_dir=out_dir,
        tracks=("B",),
        include_task_ids=cfg.include_task_ids,
        retry_infra=True,
    )
    s3 = run_benchmark_suite(contestant, cfg_retry)
    assert s3["runner_stats"]["executed_items"] == 1
    assert s3["runner_stats"]["cache_hits"] == 2
    vc3 = s3["tracks"]["B"]["full_snapshot"]["verdict_counts"]
    assert vc3 == {"PASS": 2, "FAIL": 1, "INVALID": 0, "INCONCLUSIVE": 0}

    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import time; time.sleep(30)\n", encoding="utf-8")
    timeout_out = tmp_path / "timeout_run"
    rc = cli_main(
        [
            "run",
            "--tasks-dir",
            str(TASKS_ROOT),
            "--out",
            str(timeout_out),
            "--tracks",
            "B",
            "--tasks",
            TASK_B1.name,
            "--contestant-cmd",
            json.dumps([sys.executable, str(sleeper)]),
            "--model",
            "slow-model",
            "--harness",
            "slow-harness",
            "--timeout-seconds",
            "0.5",
            "--quiet",
        ]
    )
    assert rc == 0
    t_rep = json.loads((timeout_out / "reports" / "B" / f"{TASK_B1.name}.report.json").read_text())
    assert t_rep["verdict"] == "FAIL"
    assert t_rep["termination_reason"] == "CANDIDATE_DEADLINE_VIOLATION"
    assert t_rep["error_kind"] == "CONTESTANT_WALL_TIMEOUT"


def _contestant_timeout_run_args(script: Path, out: Path) -> list[str]:
    return [
        "run", "--tasks-dir", str(TASKS_ROOT), "--out", str(out),
        "--tracks", "B", "--tasks", TASK_B1.name, "--contestant-cmd",
        json.dumps([sys.executable, str(script), "{output_path}"]),
        "--model", "test-model", "--harness", "test-harness", "--quiet",
    ]


def test_runner_contestant_timeout_defaults_to_uncapped_and_separates_cache(tmp_path: Path, capsys, monkeypatch):
    out = tmp_path / "out"
    report_path = out / "reports" / "B" / f"{TASK_B1.name}.report.json"
    contestant = tmp_path / "delayed_valid_candidate.py"
    contestant.write_text(
        "import shutil, sys, time\n"
        "time.sleep(0.2)\n"
        f"shutil.copy({str(_first_reference(TASK_B1))!r}, sys.argv[1])\n",
        encoding="utf-8",
    )
    args = _contestant_timeout_run_args(contestant, out)

    assert cli_main(args) == 0
    assert json.loads(capsys.readouterr().out)["runner_stats"]["contestant_timeout_seconds"] is None
    default = json.loads(report_path.read_text())
    assert default["verdict"] == "PASS"
    assert default["runner_meta"]["contestant_timeout_seconds"] is None
    assert cli_main(args + ["--no-contestant-timeout"]) == 0
    assert json.loads(capsys.readouterr().out)["runner_stats"]["cache_hits"] == 1

    assert cli_main(args + ["--timeout-seconds", "1800"]) == 0
    replay = json.loads(capsys.readouterr().out)["runner_stats"]
    assert replay["contestant_timeout_seconds"] == 1800.0
    assert replay["cache_hits"] == 0

    finite = ["--timeout-seconds", "0.05"]
    assert cli_main(args + finite) == 0
    assert json.loads(capsys.readouterr().out)["runner_stats"]["cache_hits"] == 0
    capped = json.loads(report_path.read_text())
    assert capped["error_kind"] == "CONTESTANT_WALL_TIMEOUT"
    assert capped["runner_meta"]["contestant_timeout_seconds"] == 0.05
    with monkeypatch.context() as m:
        m.setattr(track_b_kernel.DesignKernelTaskBundle, "verifier_revision", lambda self: 2)
        assert cli_main(args + finite) == 0
        assert json.loads(capsys.readouterr().out)["runner_stats"]["cache_hits"] == 1
        assert json.loads(report_path.read_text()) == capped

    uncapped = ["--no-contestant-timeout"]
    assert cli_main(args + uncapped) == 0
    stats = json.loads(capsys.readouterr().out)["runner_stats"]
    assert stats["contestant_timeout_seconds"] is None
    assert stats["cache_hits"] == 0
    assert "Wall-Clock Cap**: `disabled`" in (out / "summary.md").read_text()
    passed = json.loads(report_path.read_text())
    assert passed["verdict"] == "PASS"
    assert passed["official_eligible"] is False
    assert passed["runner_meta"]["contestant_timeout_seconds"] is None
    assert passed["runner_meta"]["cache_policy_digest"] != capped["runner_meta"]["cache_policy_digest"]

    assert cli_main(args + uncapped) == 0
    assert json.loads(capsys.readouterr().out)["runner_stats"]["cache_hits"] == 1
    assert cli_main(args + finite) == 0
    assert json.loads(capsys.readouterr().out)["runner_stats"]["cache_hits"] == 0
    assert json.loads(report_path.read_text())["error_kind"] == "CONTESTANT_WALL_TIMEOUT"


def test_cli_rejects_invalid_or_conflicting_contestant_timeouts(tmp_path: Path, capsys):
    args = _contestant_timeout_run_args(tmp_path / "not_run.py", tmp_path / "out")
    for bad_cap in ("0", "-1", "nan", "inf"):
        assert cli_main(args + ["--timeout-seconds", bad_cap]) == 2
        assert "finite number > 0" in capsys.readouterr().err
    with pytest.raises(SystemExit) as err:
        cli_main(args + ["--timeout-seconds", "1", "--no-contestant-timeout"])
    assert err.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_uncapped_contestant_keyboard_interrupt_reaps_process(tmp_path: Path, monkeypatch):
    waits = []
    actual_wait = subprocess.Popen.wait

    def interrupt_uncapped_wait(proc, timeout=None):
        if timeout is None:
            waits.append(proc)
            raise KeyboardInterrupt
        return actual_wait(proc, timeout=timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", interrupt_uncapped_wait)
    with pytest.raises(KeyboardInterrupt):
        _run_contestant_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=tmp_path, env=os.environ, timeout_seconds=None, log_path=tmp_path / "log",
        )
    assert len(waits) == 1
    assert waits[0].returncode == -9


def test_cli_canceled_run_uses_interrupt_status(tmp_path: Path, capsys, monkeypatch):
    from slb import cli

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "run_benchmark_suite", interrupt)
    args = _contestant_timeout_run_args(tmp_path / "not_run.py", tmp_path / "out")
    assert cli_main(args + ["--no-contestant-timeout"]) == 130
    captured = capsys.readouterr()
    assert not captured.out
    assert "Interrupted" in captured.err


def test_runner_verified_snapshot_slice_and_cli_sandbox_validation(tmp_path: Path, capsys):
    """Full snapshot Track B run produces `verified_snapshot` scope across frozen v2026.12.0 Track B entries."""
    golden_harness = tmp_path / "golden_b.py"
    golden_harness.write_text(
        f"""#!{sys.executable}
import os, pathlib, shutil, sys
task_id = os.environ["SLB_TASK_ID"]
out_p = pathlib.Path(sys.argv[1])
refs = sorted((pathlib.Path({str(TASKS_ROOT)!r}) / task_id / "references").glob("reference*.py"))
shutil.copy(refs[0], out_p)
""",
        encoding="utf-8",
    )
    golden_harness.chmod(golden_harness.stat().st_mode | stat.S_IXUSR)

    out_dir = tmp_path / "snap_run"
    contestant = ContestantSpec(
        command_template=(sys.executable, str(golden_harness), "{output_path}"),
        model="golden-ref",
        harness="ref-copy",
        knowledge_cutoff="2026-10-01",
    )
    cfg = SuiteRunConfig(
        tasks_dir=TASKS_ROOT,
        out_dir=out_dir,
        tracks=("B",),
        snapshot_path=SNAP_PATH,
    )
    summary = run_benchmark_suite(contestant, cfg)
    assert summary["summary_scope"] == "verified_snapshot"
    assert summary["snapshot_version"] == "v2026.12.0"
    assert summary["runner_stats"]["scheduled_items"] == 6
    b_full = summary["tracks"]["B"]["full_snapshot"]
    assert b_full["family_macro_avg"] == 1.0
    md_text = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "golden-ref" in md_text and "100.0%" in md_text

    # CLI rejects --sandbox docker for Track A1 (offline JSON analysis)
    rc_bad = cli_main(
        [
            "grade",
            "--task",
            str(A2_URLLIB3_TASK),
            "--track",
            "A1",
            "--candidate",
            str(A2_URLLIB3_TASK / "a1_ground_truth.json"),
            "--sandbox",
            "docker",
        ]
    )
    assert rc_bad == 2
    assert "--sandbox docker" in capsys.readouterr().err


def test_redteam_audit_sandbox_uid_junit_nofollow_and_snapshot_task_id(tmp_path: Path):
    """Red-team regression: numeric UID check, O_NOFOLLOW JUnit XML guard, and SnapshotEntry ID validation."""
    from slb.snapshot import SnapshotEntry
    from slb.track_a.a2_grader import _verify_junit_xml

    assert SandboxConfig(mode="docker", user="nobody").is_official_isolation is False
    assert SandboxConfig(mode="docker", user="65534:0").is_official_isolation is False
    assert SandboxConfig(mode="docker", user="65534:65534").is_official_isolation is True

    real_xml = tmp_path / "real.xml"
    real_xml.write_text(
        '<testsuite tests="1"><testcase classname="m" name="test_ok"/></testsuite>',
        encoding="utf-8",
    )
    sym_xml = tmp_path / "sym.xml"
    sym_xml.symlink_to(real_xml)
    j_status, _, _, _ = _verify_junit_xml(sym_xml, ["test_m.py::test_ok"])
    assert j_status == "INCOMPLETE"

    with pytest.raises(ValueError, match="Invalid snapshot_entry.task_id"):
        SnapshotEntry(
            task_id="../escape",
            track="B",
            family="fam",
            tier=1,
            quadrant="client_interaction",
            origin_date="2026-11-22",
            content_sha256="a" * 64,
        )


def test_redteam_audit_runner_fail_closed_official_timeout_symlink_and_cache(tmp_path: Path):
    """Red-team regression: require_official fail-closed, timeout/nonzero never pass, symlink rejection, policy cache."""
    contestant = ContestantSpec(
        command_template=(sys.executable, "-c", "import sys; sys.exit(0)"),
        model="m",
        harness="h",
    )
    with pytest.raises(ValueError, match="local_host_runner"):
        run_benchmark_suite(
            contestant,
            SuiteRunConfig(tasks_dir=TASKS_ROOT, out_dir=tmp_path / "off", tracks=("B",), require_official=True),
        )

    write_then_hang = tmp_path / "write_then_hang.py"
    write_then_hang.write_text(
        f"""#!{sys.executable}
import shutil, sys, time
shutil.copy({str(_first_reference(TASK_B1))!r}, sys.argv[1])
time.sleep(30)
""",
        encoding="utf-8",
    )
    c_hang = ContestantSpec(
        command_template=(sys.executable, str(write_then_hang), "{output_path}"),
        model="hang-m",
        harness="hang-h",
    )
    out_hang = tmp_path / "hang_run"
    run_benchmark_suite(
        c_hang,
        SuiteRunConfig(
            tasks_dir=TASKS_ROOT,
            out_dir=out_hang,
            tracks=("B",),
            include_task_ids=(TASK_B1.name,),
            contestant_timeout_seconds=0.5,
        ),
    )
    rep_h = json.loads((out_hang / "reports" / "B" / f"{TASK_B1.name}.report.json").read_text())
    assert rep_h["verdict"] == "FAIL"
    assert rep_h["termination_reason"] == "CANDIDATE_DEADLINE_VIOLATION"
    assert rep_h["official_eligible"] is False

    sym_submit = tmp_path / "sym_submit.py"
    sym_submit.write_text(
        f"""#!{sys.executable}
import sys
from pathlib import Path
Path(sys.argv[1]).symlink_to({str(_first_reference(TASK_B1))!r})
""",
        encoding="utf-8",
    )
    out_sym = tmp_path / "sym_run"
    run_benchmark_suite(
        ContestantSpec(command_template=(sys.executable, str(sym_submit), "{output_path}"), model="sym-m", harness="sym-h"),
        SuiteRunConfig(
            tasks_dir=TASKS_ROOT,
            out_dir=out_sym,
            tracks=("B",),
            include_task_ids=(TASK_B1.name,),
        ),
    )
    rep_s = json.loads((out_sym / "reports" / "B" / f"{TASK_B1.name}.report.json").read_text())
    assert rep_s["verdict"] == "INVALID"
    assert rep_s["error_kind"] == "SYMLINK_SUBMISSION_FORBIDDEN"

    s_again = run_benchmark_suite(
        ContestantSpec(command_template=(sys.executable, str(sym_submit), "{output_path}"), model="sym-m", harness="sym-h"),
        SuiteRunConfig(
            tasks_dir=TASKS_ROOT,
            out_dir=out_sym,
            tracks=("B",),
            include_task_ids=(TASK_B1.name,),
            contestant_timeout_seconds=123.0,
        ),
    )
    assert s_again["runner_stats"]["executed_items"] == 1
    assert s_again["runner_stats"]["cache_hits"] == 0


def test_runner_dry_run_and_cache_from_delta_execution(tmp_path: Path, capsys):
    """`--dry-run` and `--cache-from` enable zero-side-effect cost preview and delta-only execution."""
    call_log = tmp_path / "calls.log"
    helper = tmp_path / "mock_b.py"
    helper.write_text(
        "\n".join(
            [
                "import pathlib, shutil, sys",
                f"log_p = pathlib.Path({str(call_log)!r})",
                "task_id, out_p = sys.argv[1], pathlib.Path(sys.argv[2])",
                "with log_p.open('a', encoding='utf-8') as f:",
                "    f.write(task_id + '\\n')",
                f"refs = sorted((pathlib.Path({str(TASKS_ROOT)!r}) / task_id / 'references').glob('reference*.py'))",
                "out_p.parent.mkdir(parents=True, exist_ok=True)",
                "shutil.copyfile(refs[0], out_p)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    task_old = TASK_B1.name
    task_new = TASK_B2.name
    cmd_tpl = (sys.executable, str(helper), "{task_id}", "{output_path}")
    contestant = ContestantSpec(
        command_template=cmd_tpl,
        model="delta-model",
        harness="delta-harness",
    )

    v1_out = tmp_path / "v1_out"
    s1 = run_benchmark_suite(
        contestant,
        SuiteRunConfig(
            tasks_dir=TASKS_ROOT,
            out_dir=v1_out,
            tracks=("B",),
            include_task_ids=(task_old,),
        ),
    )
    assert s1["runner_stats"]["executed_items"] == 1
    assert s1["runner_stats"]["cache_hits"] == 0
    assert call_log.read_text(encoding="utf-8").splitlines() == [task_old]
    v1_report = v1_out / "reports" / "B" / f"{task_old}.report.json"
    v1_before = v1_report.read_bytes()

    v2_out = tmp_path / "v2_out"
    plan = run_benchmark_suite(
        contestant,
        SuiteRunConfig(
            tasks_dir=TASKS_ROOT,
            out_dir=v2_out,
            tracks=("B",),
            include_task_ids=(task_old, task_new),
            cache_from_dirs=(v1_out,),
            dry_run=True,
        ),
    )
    assert plan["dry_run"] is True
    assert not v2_out.exists()
    assert call_log.read_text(encoding="utf-8").splitlines() == [task_old]
    assert (plan["scheduled_items"], plan["cache_hits"], plan["local_cache_hits"], plan["external_cache_hits"], plan["would_execute_items"]) == (2, 1, 0, 1, 1)
    by_id = {row["task_id"]: row for row in plan["items"]}
    assert by_id[task_old]["action"] == "CACHED_EXTERNAL" and by_id[task_old]["reason"] == "CACHE_HIT"
    assert by_id[task_new]["action"] == "RUN" and by_id[task_new]["reason"] == "NEW"

    changed_contestant = ContestantSpec(
        command_template=cmd_tpl,
        model="other-model",
        harness="delta-harness",
    )
    mismatch_plan = run_benchmark_suite(
        changed_contestant,
        SuiteRunConfig(
            tasks_dir=TASKS_ROOT,
            out_dir=v2_out,
            tracks=("B",),
            include_task_ids=(task_old, task_new),
            cache_from_dirs=(v1_out,),
            dry_run=True,
        ),
    )
    assert mismatch_plan["would_execute_items"] == 2
    mm_by_id = {row["task_id"]: row for row in mismatch_plan["items"]}
    assert mm_by_id[task_old]["reason"] == "POLICY_MISMATCH"
    assert mm_by_id[task_new]["reason"] == "NEW"
    assert not v2_out.exists()

    rc = cli_main(
        [
            "run",
            "--tasks-dir",
            str(TASKS_ROOT),
            "--out",
            str(v2_out),
            "--tracks",
            "B",
            "--tasks",
            task_old,
            task_new,
            "--model",
            "delta-model",
            "--harness",
            "delta-harness",
            "--contestant-cmd",
            json.dumps(list(cmd_tpl)),
            "--cache-from",
            str(v1_out),
            "--quiet",
        ]
    )
    assert rc == 0
    s2 = json.loads(capsys.readouterr().out)
    assert s2["runner_stats"]["scheduled_items"] == 2
    assert s2["runner_stats"]["cache_hits"] == 1
    assert s2["runner_stats"]["external_cache_hits"] == 1
    assert s2["runner_stats"]["executed_items"] == 1
    assert call_log.read_text(encoding="utf-8").splitlines() == [task_old, task_new]
    assert v1_report.read_bytes() == v1_before
    assert (v2_out / "reports" / "B" / f"{task_old}.report.json").is_file()
    assert (v2_out / "reports" / "B" / f"{task_new}.report.json").is_file()
    assert (v2_out / "submissions" / "B" / task_old / "solution.py").is_file()

    rc_dry = cli_main(
        [
            "run",
            "--tasks-dir",
            str(TASKS_ROOT),
            "--out",
            str(v2_out),
            "--tracks",
            "B",
            "--tasks",
            task_old,
            task_new,
            "--model",
            "delta-model",
            "--harness",
            "delta-harness",
            "--contestant-cmd",
            json.dumps(list(cmd_tpl)),
            "--dry-run",
            "--quiet",
        ]
    )
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["local_cache_hits"] == 2 and dry_out["would_execute_items"] == 0


@pytest.fixture
def stale_b_cache(tmp_path: Path, monkeypatch):
    contestant = ContestantSpec(
        command_template=(sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('pass')",
                          "{output_path}"),
        model="mock", harness="local",
    )
    cfg = SuiteRunConfig(tasks_dir=TASKS_ROOT, out_dir=tmp_path / "old", include_task_ids=(TASK_B1.name,))
    revision = 1
    grades = []

    def worker(stage, runner, kernel, seed, deadline, *, language):
        grades.append((seed, (stage / "solution.py").read_bytes()))
        gates = {name: {"passed": True, "checks_run": 1} for name in track_b_kernel._GATE_NAMES}
        if revision == 2:
            gates["gate1_safety"].update(passed=False, failure="new check", counterexample={})
        return {"status": "evaluated", "gates": gates}

    monkeypatch.setattr(track_b_kernel, "_run_worker", worker)
    monkeypatch.setattr(track_b_kernel.DesignKernelTaskBundle, "verifier_revision", lambda self: revision)
    run_benchmark_suite(contestant, cfg)
    report = Path("reports") / "B" / f"{TASK_B1.name}.report.json"
    old = json.loads((cfg.out_dir / report).read_text())
    assert old["verdict"] == "PASS"
    old["stats"]["seed"] = 731  # A saved non-default seed must survive regrading.
    (cfg.out_dir / report).write_text(json.dumps(old))
    revision = 2
    grades.clear()
    monkeypatch.setattr("slb.runner._run_contestant_process", lambda *a, **kw: pytest.fail("contestant rerun"))
    return contestant, cfg, report, grades


@pytest.mark.parametrize("external", [False, True], ids=["local", "external"])
def test_runner_b_cache_regrade(stale_b_cache, external):
    contestant, cfg, report, grades = stale_b_cache
    source = cfg.out_dir
    prior = json.loads((source / report).read_bytes())
    prior["runner_meta"].update(grader_image_id="old image", original_sha256="old hash",
                                regraded_from="old report", other_review_marker=True,
                                token_usage={"total_tokens": 19})
    (source / report).write_text(json.dumps(prior))
    before = (source / report).read_bytes()
    if external:
        cfg = replace(cfg, out_dir=source.with_name("new"), cache_from_dirs=(source,))

    plan = run_benchmark_suite(contestant, replace(cfg, dry_run=True))
    assert not grades and (source / report).read_bytes() == before
    assert plan["would_execute_items"] == 0
    result = run_benchmark_suite(contestant, cfg)
    assert result["runner_stats"]["executed_items"] == 0
    new = json.loads((cfg.out_dir / report).read_text())
    assert (plan["items"][0]["action"], new["verdict"]) == ("REGRADE", "FAIL")
    assert plan["items"][0]["verdict"] is None
    assert new["verifier_revision"] == 2 and new["stats"]["seed"] == 731
    assert new["official_eligible"] is False
    assert new["submission_sha256"] == prior["submission_sha256"]
    meta = new["runner_meta"]
    assert meta["regraded_from_revision"] == 1
    assert not set(meta) & {"grader_image_id", "original_sha256", "regraded_from", "other_review_marker"}
    for key in ("contestant_wall_seconds", "contestant_exit_code", "token_usage", "contestant_fingerprint"):
        assert meta[key] == prior["runner_meta"][key]
    again = run_benchmark_suite(contestant, replace(cfg, cache_from_dirs=()))
    assert again["runner_stats"]["cache_hits"] == 1
    assert again["tracks"]["B"]["full_snapshot"]["verdict_counts"]["FAIL"] == 1
    assert grades == [(731, b"pass")]
    if external:
        assert (source / report).read_bytes() == before


@pytest.mark.parametrize("damage", ["no_digest", "changed", "missing", "no_seed", "bad_revision"])
def test_runner_b_regrade_requires_bound_submission(stale_b_cache, damage):
    contestant, cfg, report, grades = stale_b_cache
    answer = cfg.out_dir / "submissions" / "B" / TASK_B1.name / "solution.py"
    if damage in ("no_digest", "no_seed", "bad_revision"):
        path = cfg.out_dir / report
        old = json.loads(path.read_text())
        if damage == "no_digest":
            del old["submission_sha256"]
        elif damage == "no_seed":
            del old["stats"]["seed"]
        else:
            old["verifier_revision"] = True
        path.write_text(json.dumps(old))
    elif damage == "changed":
        answer.write_text("changed")
    else:
        answer.unlink()
    before = (cfg.out_dir / report).read_bytes()
    for dry in (True, False):
        with pytest.raises(ValueError):
            run_benchmark_suite(contestant, replace(cfg, dry_run=dry))
    assert (cfg.out_dir / report).read_bytes() == before
    assert not grades


@pytest.mark.parametrize("damage", [None, "hash", "seed", "eligibility", "submission"])
def test_b_regrade_legacy_evidence(stale_b_cache, damage):
    contestant, cfg, report, grades = stale_b_cache
    path = cfg.out_dir / report
    raw = json.loads(path.read_bytes())
    reviewed = json.loads(path.read_bytes())
    del raw["submission_sha256"], raw["verifier_revision"]
    path.write_text(json.dumps(raw))
    reviewed["runner_meta"].update(
        original_sha256=sha256(path.read_bytes()).hexdigest(),
        regraded_from=str(report), grader_image_id="sha256:" + "1" * 64,
    )
    if damage == "hash":
        reviewed["runner_meta"]["original_sha256"] = "0" * 64
    elif damage == "seed":
        reviewed["stats"]["seed"] += 1
    elif damage == "eligibility":
        reviewed["official_eligible"] = True
    elif damage == "submission":
        reviewed["submission_sha256"] = "0" * 64
    review = cfg.out_dir / "adjudication/B" / path.name
    review.parent.mkdir(parents=True)
    review.write_text(json.dumps(reviewed))
    replay = replace(cfg, out_dir=cfg.out_dir.with_name("new"), cache_from_dirs=(cfg.out_dir,))
    if damage:
        with pytest.raises(ValueError):
            run_benchmark_suite(contestant, replay)
        assert not grades
    else:
        run_benchmark_suite(contestant, replay)
        assert grades == [(731, b"pass")]
        assert json.loads((replay.out_dir / report).read_bytes())["verdict"] == "FAIL"
    assert json.loads(path.read_bytes()) == raw


def test_rolling_snapshot_schedules_active_48_from_checkout(tmp_path, capsys):
    examples = REPO_ROOT / "examples"
    out = tmp_path / "preview"
    assert cli_main([
        "run", "--dry-run", "--tasks-dir", str(examples), "--out", str(out),
        "--snapshot", str(examples / "snapshots/v2027.03.0.public.json"),
        "--tracks", "A1", "A2", "B", "C", "--track-a-joint", "--track-c-joint",
        "--sandbox", "docker", "--contestant-sandbox", "docker", "--require-official",
        "--model", "preview", "--harness", "preview", "--contestant-cmd", '["false"]',
    ]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["scheduled_items"] == plan["would_execute_items"] == 64
    actual = {(item["task_id"], item["track"]) for item in plan["items"]}
    manifest = json.loads((examples / "snapshots/v2027.03.0.public.json").read_text())
    assert actual == {(e["task_id"], e["track"]) for e in manifest["entries"] if not e["retired"]}
    assert len({tid for tid, _ in actual}) == 48
    assert not out.exists()


def test_rolling_snapshot_rejects_duplicate_or_external_bundle(tmp_path):
    from slb.runner import _discover_scheduled_items

    bank = tmp_path / "bank"
    wave = bank / "tasks_v2_1"
    wave.mkdir(parents=True)
    cfg = SuiteRunConfig(tasks_dir=bank, out_dir=tmp_path / "out",
                         snapshot_path=SNAP_PATH, include_task_ids=(TASK_B3.name,))
    (wave / TASK_B3.name).symlink_to(TASK_B3, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes tasks_dir"):
        _discover_scheduled_items(cfg)
    (bank / TASK_B3.name).mkdir()
    with pytest.raises(ValueError, match="Ambiguous snapshot task"):
        _discover_scheduled_items(cfg)


@pytest.mark.parametrize(("exit_code", "verdict"), [(0, "INVALID"), (1, "INCONCLUSIVE")])
@pytest.mark.parametrize("track", ["B", "A1"])
def test_completed_without_answer_is_not_a_client_outage(tmp_path, exit_code, verdict, track):
    client = tmp_path / "client"
    # B exports a starter. Simulate a client saving it under the wrong name.
    move = "mv solution.py wrong_name.py" if track == "B" else ":"
    client.write_text(f"#!/bin/sh\nset -e\n{move}\nexit {exit_code}\n")
    client.chmod(0o755)
    task = TASK_B3 if track == "B" else A2_URLLIB3_TASK
    harness = REPO_ROOT / "examples/harnesses/codex_contestant.py"
    out = tmp_path / "run"
    assert cli_main([
        "run", "--tasks-dir", str(TASKS_ROOT), "--out", str(out),
        "--tasks", task.name, "--tracks", track,
        "--model", "gpt-6.3-astra", "--harness", "codex-exec",
        "--contestant-cmd", json.dumps([
            sys.executable, str(harness), "--codex-bin", str(client),
            "--export-dir", "{export_dir}", "--output", "{output_path}", "--track", "{track}",
        ]),
    ]) == 0
    report = json.loads((out / "reports" / track / f"{task.name}.report.json").read_text())
    assert report["verdict"] == verdict
    assert report["runner_meta"]["contestant_outcome"] == ("OK" if exit_code == 0 else "NONZERO")
