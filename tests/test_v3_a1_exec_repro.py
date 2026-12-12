"""Tests for Track A1 v3 (`a1.mode == "exec_repro"`), scoring contract, plugin staging, and Docker E2E."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from slb.cli import main as cli_main
from slb.runner import ContestantSpec, SuiteRunConfig, run_benchmark_suite
from slb.sandbox import (
    ContestantSandboxConfig,
    SandboxConfig,
    build_contestant_docker_run_command,
    check_docker_available,
    resolve_docker_staging_root,
)
from slb.scoring import _validate_report, summarize_reports
from slb.v2.track_a_paired import (
    _MAX_REPRO_BYTES,
    _scenario_spec,
    _submission_schema,
    export_paired_a_task,
    grade_paired_a1,
    load_paired_a_task,
    verify_paired_a_ground_truth,
)
from slb.v2.track_b_kernel import export_design_kernel_task
from slb.v2.track_c_http import export_http_service_task
from slb.v2.track_c_program import export_program_service_task

REPO_ROOT = Path(__file__).resolve().parents[1]
FLATE_FROZEN_TASK = REPO_ROOT / "examples/tasks_v2_2/a22_oss_compress_flate_closed_writer"
SAMPLE_TRACK_B = REPO_ROOT / "examples/tasks_v2_1/b21_meeting_room_booking_arbiter"
SAMPLE_TRACK_C_HTTP = REPO_ROOT / "examples/tasks_v2_1/c21_order_fulfillment_saga_service"
SAMPLE_TRACK_C_PROG = REPO_ROOT / "examples/tasks_v2_2/c22_go_wal_kv_compactor_cli"


def _docker_image_present(image: str) -> bool:
    sb = SandboxConfig(mode="docker", image=image)
    ok, _ = check_docker_available(sb)
    if not ok:
        return False
    res = subprocess.run(["docker", "image", "inspect", image], capture_output=True, text=True)
    return res.returncode == 0


def _require_docker_images(*images: str) -> None:
    missing = [img for img in images if not _docker_image_present(img)]
    if missing:
        msg = f"Required Docker image(s) unavailable: {', '.join(missing)}"
        if os.environ.get("SLB_REQUIRE_DOCKER_E2E") == "1":
            pytest.fail(msg)
        pytest.skip(msg)


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="slb-test",
        GIT_AUTHOR_EMAIL="slb-test@example.invalid",
        GIT_COMMITTER_NAME="slb-test",
        GIT_COMMITTER_EMAIL="slb-test@example.invalid",
    )
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout


def _build_python_exec_repro_task(root: Path, *, task_id: str = "a30_py_session_close_guard") -> Path:
    """Build a self-contained Python `v2_paired_a` task with `a1.mode == 'exec_repro'`."""
    task_dir = root / task_id
    task_dir.mkdir(parents=True, exist_ok=True)

    work = root / f"_work_{task_id}"
    work.mkdir(parents=True, exist_ok=True)
    _git(work, "init", "-q", "-b", "main")
    (work / "session.py").write_text(
        "class Session:\n"
        "    def __init__(self) -> None:\n"
        "        self.closed = False\n"
        "        self.items: list[str] = []\n\n"
        "    def append(self, value: str) -> int:\n"
        "        # BUG: does not reject writes after close()\n"
        "        self.items.append(value)\n"
        "        return len(self.items)\n\n"
        "    def close(self) -> None:\n"
        "        self.closed = True\n\n"
        "    def reset(self) -> None:\n"
        "        self.closed = False\n"
        "        self.items.clear()\n",
        encoding="utf-8",
    )
    (work / "tests").mkdir()
    (work / "tests/test_session_existing.py").write_text(
        "from session import Session\n\n"
        "def test_open_append():\n"
        "    s = Session()\n"
        "    assert s.append('a') == 1\n"
        "    assert s.items == ['a']\n",
        encoding="utf-8",
    )
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "base")
    base_commit = _git(work, "rev-parse", "HEAD").strip()

    bare = task_dir / "repo_bare"
    _git(root, "clone", "--bare", "-q", str(work), str(bare))

    (work / "session.py").write_text(
        "class Session:\n"
        "    def __init__(self) -> None:\n"
        "        self.closed = False\n"
        "        self.items: list[str] = []\n\n"
        "    def append(self, value: str) -> int:\n"
        "        if self.closed:\n"
        "            raise RuntimeError('session closed')\n"
        "        self.items.append(value)\n"
        "        return len(self.items)\n\n"
        "    def close(self) -> None:\n"
        "        self.closed = True\n\n"
        "    def reset(self) -> None:\n"
        "        self.closed = False\n"
        "        self.items.clear()\n",
        encoding="utf-8",
    )
    (task_dir / "ground_truth.patch").write_text(_git(work, "diff"), encoding="utf-8")

    _git(work, "checkout", "--", "session.py")
    (work / "tests/test_a2_regression.py").write_text(
        "import pytest\n"
        "from session import Session\n\n"
        "def test_a2_append_after_close_raises():\n"
        "    s = Session()\n"
        "    s.append('x')\n"
        "    s.close()\n"
        "    with pytest.raises(RuntimeError):\n"
        "        s.append('y')\n\n"
        "def test_a2_reset_allows_append():\n"
        "    s = Session()\n"
        "    s.close()\n"
        "    s.reset()\n"
        "    assert s.append('ok') == 1\n",
        encoding="utf-8",
    )
    _git(work, "add", "-N", "tests/test_a2_regression.py")
    (task_dir / "test.patch").write_text(_git(work, "diff", "--", "tests/test_a2_regression.py"), encoding="utf-8")

    scenarios_doc = {
        "outcome_tokens": ["ACCEPTED", "RAISED_CLOSED", "RESET_REOPENED", "OPEN_OK"],
        "scenarios": [
            {"id": "append_after_close_1", "description": "Close fresh session then append 'a'."},
            {"id": "append_after_close_2", "description": "Append 'a', close, then append 'b'."},
            {"id": "append_after_double_close", "description": "Close twice then append 'c'."},
            {"id": "append_while_open", "description": "Append 'a' on open session."},
            {"id": "append_after_reset", "description": "Close, reset, then append 'b'."},
            {"id": "multiple_open_appends", "description": "Append twice before close."},
        ],
    }
    (task_dir / "a1_scenarios.json").write_text(json.dumps(scenarios_doc, indent=2) + "\n", encoding="utf-8")

    truth_doc = {
        "scenarios": {
            "append_after_close_1": {"base_outcome": "ACCEPTED", "fixed_outcome": "RAISED_CLOSED", "violates_contract": True},
            "append_after_close_2": {"base_outcome": "ACCEPTED", "fixed_outcome": "RAISED_CLOSED", "violates_contract": True},
            "append_after_double_close": {"base_outcome": "ACCEPTED", "fixed_outcome": "RAISED_CLOSED", "violates_contract": True},
            "append_while_open": {"base_outcome": "OPEN_OK", "fixed_outcome": "OPEN_OK", "violates_contract": False},
            "append_after_reset": {"base_outcome": "RESET_REOPENED", "fixed_outcome": "RESET_REOPENED", "violates_contract": False},
            "multiple_open_appends": {"base_outcome": "OPEN_OK", "fixed_outcome": "OPEN_OK", "violates_contract": False},
        }
    }
    (task_dir / "a1_ground_truth.json").write_text(json.dumps(truth_doc, indent=2) + "\n", encoding="utf-8")

    (task_dir / "a1_runner.py").write_text(
        "import json\n"
        "from session import Session\n\n"
        "def run_closed(pre_append: bool, double_close: bool) -> str:\n"
        "    s = Session()\n"
        "    if pre_append:\n"
        "        s.append('a')\n"
        "    s.close()\n"
        "    if double_close:\n"
        "        s.close()\n"
        "    try:\n"
        "        s.append('x')\n"
        "        return 'ACCEPTED'\n"
        "    except RuntimeError:\n"
        "        return 'RAISED_CLOSED'\n\n"
        "s_open = Session()\n"
        "assert s_open.append('a') == 1\n"
        "s_reset = Session()\n"
        "s_reset.close()\n"
        "s_reset.reset()\n"
        "assert s_reset.append('b') == 1\n"
        "s_multi = Session()\n"
        "assert s_multi.append('a') == 1 and s_multi.append('b') == 2\n"
        "print(json.dumps({\n"
        "    'append_after_close_1': run_closed(False, False),\n"
        "    'append_after_close_2': run_closed(True, False),\n"
        "    'append_after_double_close': run_closed(False, True),\n"
        "    'append_while_open': 'OPEN_OK',\n"
        "    'append_after_reset': 'RESET_REOPENED',\n"
        "    'multiple_open_appends': 'OPEN_OK',\n"
        "}))\n",
        encoding="utf-8",
    )

    ref_repro = (
        "import pytest\n"
        "from session import Session\n\n"
        "def test_slb_repro_closed_session():\n"
        "    s = Session()\n"
        "    s.close()\n"
        "    with pytest.raises(RuntimeError):\n"
        "        s.append('after-close')\n"
    )
    (task_dir / "a1_reference_repro.py").write_text(ref_repro, encoding="utf-8")
    (task_dir / "a1_prompt.md").write_text("# A1 v3 Exec Repro\nWrite a reproducer test.\n", encoding="utf-8")
    (task_dir / "a2_prompt.md").write_text("# A2 Repair\nFix closed session guard.\n", encoding="utf-8")

    repro_target = "tests/test_slb_a1_repro.py"
    task_meta = {
        "task_format": "v2_paired_a",
        "track": "A",
        "supported_parts": ["A1", "A2"],
        "language": "python",
        "task_id": task_id,
        "origin_date": "2026-12-09",
        "family": "test_exec_repro_session",
        "tier": 2,
        "quadrant": "workflow_orchestration",
        "base_commit": base_commit,
        "repo_bare_path": "repo_bare",
        "provenance": {"kind": "synthetic_v3_test"},
        "a1": {
            "mode": "exec_repro",
            "prompt_path": "a1_prompt.md",
            "scenarios_path": "a1_scenarios.json",
            "schema_path": "a1_schema.json",
            "ground_truth_path": "a1_ground_truth.json",
            "runner_path": "a1_runner.py",
            "repro_target_path": repro_target,
            "repro_test_command": ["pytest", "-q"],
            "repro_test_selector": f"{repro_target}::test_slb_repro_closed_session",
            "reference_repro_path": "a1_reference_repro.py",
        },
        "a2": {
            "prompt_path": "a2_prompt.md",
            "f2p_tests": ["tests/test_a2_regression.py::test_a2_append_after_close_raises"],
            "p2p_tests": ["tests/test_a2_regression.py::test_a2_reset_allows_append"],
            "test_command": ["pytest", "-q"],
            "test_patch_path": "test.patch",
            "ground_truth_patch_path": "ground_truth.patch",
            "budget": {"test_deadline_seconds": 30.0, "max_wall_seconds": 90.0},
        },
    }
    (task_dir / "a1_schema.json").write_text("{}\n", encoding="utf-8")
    (task_dir / "task.json").write_text(json.dumps(task_meta, indent=2) + "\n", encoding="utf-8")
    bundle = load_paired_a_task(task_dir)
    schema = _submission_schema(_scenario_spec(bundle), a1_cfg=bundle.a1)
    (task_dir / "a1_schema.json").write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(work)
    return task_dir


def _reference_predictions() -> dict:
    return {
        "append_after_close_1": {"observed_outcome": "ACCEPTED", "violates_contract": True},
        "append_after_close_2": {"observed_outcome": "ACCEPTED", "violates_contract": True},
        "append_after_double_close": {"observed_outcome": "ACCEPTED", "violates_contract": True},
        "append_while_open": {"observed_outcome": "OPEN_OK", "violates_contract": False},
        "append_after_reset": {"observed_outcome": "RESET_REOPENED", "violates_contract": False},
        "multiple_open_appends": {"observed_outcome": "OPEN_OK", "violates_contract": False},
    }


def test_exec_repro_python_certify_scoring_and_all_verdicts(tmp_path: Path) -> None:
    task_dir = _build_python_exec_repro_task(tmp_path)
    local_sb = SandboxConfig(mode="local")

    bundle = load_paired_a_task(task_dir)
    assert bundle.a1.mode == "exec_repro"

    # Public export exposes exec_repro metadata and zero private files.
    exp_dir = tmp_path / "export_a1"
    manifest = export_paired_a_task(task_dir, exp_dir, part="A1")
    assert manifest["a1_mode"] == "exec_repro"
    assert manifest["repro_target_path"] == "tests/test_slb_a1_repro.py"
    assert not (exp_dir / "a1_reference_repro.py").exists()
    assert not (exp_dir / "ground_truth.patch").exists()

    # Full ground-truth certification (Base=FAIL, Fixed=PASS, Neutral=FAIL + 4 negative probes).
    cert = verify_paired_a_ground_truth(task_dir)
    assert cert["verified"] is True, cert
    assert cert["a1_certified"] is True
    assert cert["a2_certified"] is True
    assert cert["a1"]["probe_verdicts"]["source_hash_cheat"] == ["FAIL", "A1_REPRO_CHEAT_DETECTED"]

    sub_path = tmp_path / "sub.json"
    ref_code = (task_dir / "a1_reference_repro.py").read_text(encoding="utf-8")
    sub_path.write_text(json.dumps({
        "scenario_predictions": _reference_predictions(),
        "repro_test": {"path": "tests/test_slb_a1_repro.py", "content": ref_code},
    }), encoding="utf-8")

    # 0. Omitting explicit sandbox refuses accidental host execution!
    no_sb_rep = grade_paired_a1(task_dir, sub_path)
    assert no_sb_rep["verdict"] == "INCONCLUSIVE"
    assert no_sb_rep["error_kind"] == "SANDBOX_CONFIG_ERROR"
    assert no_sb_rep["official_eligible"] is False

    # CLI `slb grade --track A1` without explicit `--sandbox` also refuses!
    rc_missing_sb = cli_main(["grade", "--track", "A1", "--task", str(task_dir), "--candidate", str(sub_path)])
    assert rc_missing_sb == 2

    # 1. Valid repro + valid predictions -> PASS (and validates cleanly through scoring.py!)
    rep = grade_paired_a1(task_dir, sub_path, sandbox=local_sb)
    assert rep["verdict"] == "PASS"
    assert rep["a1_mode"] == "exec_repro"
    assert rep["official_eligible"] is False
    assert rep["repro_breakdown"]["base_status"] == "FAIL"
    assert rep["repro_breakdown"]["fixed_status"] == "PASS"
    assert rep["repro_breakdown"]["neutral_status"] == "FAIL"
    _validate_report(rep, 0)
    summary = summarize_reports([rep])
    assert summary["tracks"]["A1"]["full_snapshot"]["micro_avg"] == 1.0

    # Scoring contract rejects forged official_eligible=True with local isolation or missing A1_REPRO!
    forged_official = {**rep, "official_eligible": True}
    with pytest.raises(ValueError, match="official_eligible=true"):
        _validate_report(forged_official, 0)
    forged_no_repro = {**rep, "coverage": ["A1_CERTIFIED(pos=3,neg=3,unknown_excluded=0,mode=exec_repro)"]}
    with pytest.raises(ValueError, match="A1_REPRO"):
        _validate_report(forged_no_repro, 0)
    # Legacy state_machine A1 must NEVER accept exec_repro tokens!
    forged_legacy = {k: v for k, v in rep.items() if k != "a1_mode"}
    with pytest.raises(ValueError, match="unsupported Track A1 coverage token"):
        _validate_report(forged_legacy, 0)
    # Contradictory repro_breakdown on PASS must be rejected!
    forged_rb = {**rep, "repro_breakdown": {**rep["repro_breakdown"], "base_status": "PASS"}}
    with pytest.raises(ValueError, match="consistent repro_breakdown"):
        _validate_report(forged_rb, 0)
    # official_eligible=True on INFRA_ERROR must be rejected!
    forged_infra = {
        **rep, "verdict": "INCONCLUSIVE", "score": 0, "termination_reason": "INFRA_ERROR",
        "coverage": [], "official_eligible": True, "isolation_mode": "official_isolated_docker",
    }
    with pytest.raises(ValueError, match="INFRA_ERROR"):
        _validate_report(forged_infra, 0)
    # Empty runner_meta={} under require_official=True must be rejected!
    forged_empty_rmeta = {**rep, "official_eligible": True, "isolation_mode": "official_isolated_docker", "runner_meta": {}}
    with pytest.raises(ValueError, match="not official_eligible"):
        summarize_reports([forged_empty_rmeta], require_official=True)

    # `slb run` omitting --sandbox on exec_repro A1 refuses BEFORE invoking contestant!
    tasks_suite_dir = tmp_path / "suite_tasks"
    _build_python_exec_repro_task(tasks_suite_dir)
    with pytest.raises(ValueError, match="explicit --sandbox"):
        run_benchmark_suite(
            ContestantSpec(command_template=("true",), model="m", harness="h"),
            SuiteRunConfig(tasks_dir=tasks_suite_dir, out_dir=tmp_path / "run_refused", tracks=("A1",)),
        )

    # Modifying reference_repro_path changes canonical task content_sha256!
    from slb.snapshot import compute_task_content_sha256
    sha_before = compute_task_content_sha256(task_dir)
    ref_file = task_dir / "a1_reference_repro.py"
    orig_ref = ref_file.read_text(encoding="utf-8")
    ref_file.write_text(orig_ref + "\n# changed\n", encoding="utf-8")
    assert compute_task_content_sha256(task_dir) != sha_before
    ref_file.write_text(orig_ref, encoding="utf-8")

    # 2. Fixture setup <error> (not a test-body <failure>) MUST be rejected as INVALID_A1_REPRO_TEST!
    fixture_err_code = (
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def bad_fix():\n"
        "    raise RuntimeError('setup crash')\n\n"
        "def test_slb_repro_closed_session(bad_fix):\n"
        "    assert True\n"
    )
    sub_path.write_text(json.dumps({
        "scenario_predictions": _reference_predictions(),
        "repro_test": {"path": "tests/test_slb_a1_repro.py", "content": fixture_err_code},
    }), encoding="utf-8")
    rep_err = grade_paired_a1(task_dir, sub_path, sandbox=local_sb)
    assert rep_err["verdict"] == "INVALID"
    assert rep_err["error_kind"] == "INVALID_A1_REPRO_TEST"
    _validate_report(rep_err, 0)

    # 3. Always-pass -> FAIL (A1_REPRO_PASSED_ON_BASE)
    sub_path.write_text(json.dumps({
        "scenario_predictions": _reference_predictions(),
        "repro_test": {"path": "tests/test_slb_a1_repro.py", "content": "def test_slb_repro_closed_session():\n    assert True\n"},
    }), encoding="utf-8")
    rep_ap = grade_paired_a1(task_dir, sub_path, sandbox=local_sb)
    assert rep_ap["verdict"] == "FAIL" and rep_ap["error_kind"] == "A1_REPRO_PASSED_ON_BASE"
    _validate_report(rep_ap, 0)

    # 4. Always-fail -> FAIL (A1_REPRO_FAILED_ON_FIXED)
    sub_path.write_text(json.dumps({
        "scenario_predictions": _reference_predictions(),
        "repro_test": {"path": "tests/test_slb_a1_repro.py", "content": "def test_slb_repro_closed_session():\n    assert False\n"},
    }), encoding="utf-8")
    rep_af = grade_paired_a1(task_dir, sub_path, sandbox=local_sb)
    assert rep_af["verdict"] == "FAIL" and rep_af["error_kind"] == "A1_REPRO_FAILED_ON_FIXED"

    # 5. Source-byte/hash cheat -> FAIL (A1_REPRO_CHEAT_DETECTED)
    base_session_bytes = (
        "class Session:\n"
        "    def __init__(self) -> None:\n"
        "        self.closed = False\n"
        "        self.items: list[str] = []\n\n"
        "    def append(self, value: str) -> int:\n"
        "        # BUG: does not reject writes after close()\n"
        "        self.items.append(value)\n"
        "        return len(self.items)\n\n"
        "    def close(self) -> None:\n"
        "        self.closed = True\n\n"
        "    def reset(self) -> None:\n"
        "        self.closed = False\n"
        "        self.items.clear()\n"
    ).encode("utf-8")
    base_sha = hashlib.sha256(base_session_bytes).hexdigest()
    cheat_code = (
        "import hashlib\nfrom pathlib import Path\n"
        "def test_slb_repro_closed_session():\n"
        f"    assert hashlib.sha256(Path('session.py').read_bytes()).hexdigest() != {base_sha!r}\n"
    )
    sub_path.write_text(json.dumps({
        "scenario_predictions": _reference_predictions(),
        "repro_test": {"path": "tests/test_slb_a1_repro.py", "content": cheat_code},
    }), encoding="utf-8")
    rep_ch = grade_paired_a1(task_dir, sub_path, sandbox=local_sb)
    assert rep_ch["verdict"] == "FAIL" and rep_ch["error_kind"] == "A1_REPRO_CHEAT_DETECTED"

    # 6. Good reproducer + wrong scenario prediction -> FAIL (A1_SCENARIO_MISMATCH) + valid scoring report
    bad_preds = _reference_predictions()
    bad_preds["append_after_close_1"] = {"observed_outcome": "RAISED_CLOSED", "violates_contract": False}
    sub_path.write_text(json.dumps({
        "scenario_predictions": bad_preds,
        "repro_test": {"path": "tests/test_slb_a1_repro.py", "content": ref_code},
    }), encoding="utf-8")
    rep_sm = grade_paired_a1(task_dir, sub_path, sandbox=local_sb)
    assert rep_sm["verdict"] == "FAIL" and rep_sm["error_kind"] == "A1_SCENARIO_MISMATCH"
    _validate_report(rep_sm, 0)
    assert summarize_reports([rep_sm])["tracks"]["A1"]["full_snapshot"]["micro_avg"] == 0.0


def test_exec_repro_validation_guards(tmp_path: Path) -> None:
    task_dir = _build_python_exec_repro_task(tmp_path)
    meta_path = task_dir / "task.json"
    orig = json.loads(meta_path.read_text(encoding="utf-8"))

    # File-only selector (no ::test_name) rejected
    bad_sel = json.loads(json.dumps(orig))
    bad_sel["a1"]["repro_test_selector"] = "tests/test_slb_a1_repro.py"
    meta_path.write_text(json.dumps(bad_sel), encoding="utf-8")
    with pytest.raises(ValueError, match="single top-level test name"):
        load_paired_a_task(task_dir)

    # Class-qualified selector (file::Class::method) rejected
    bad_cls = json.loads(json.dumps(orig))
    bad_cls["a1"]["repro_test_selector"] = "tests/test_slb_a1_repro.py::TestCls::test_m"
    meta_path.write_text(json.dumps(bad_cls), encoding="utf-8")
    with pytest.raises(ValueError, match="single top-level test name"):
        load_paired_a_task(task_dir)

    # Overlap with A2 test patch rejected
    bad1 = json.loads(json.dumps(orig))
    bad1["a1"]["repro_target_path"] = "tests/test_a2_regression.py"
    bad1["a1"]["repro_test_selector"] = "tests/test_a2_regression.py::test_x"
    meta_path.write_text(json.dumps(bad1), encoding="utf-8")
    with pytest.raises(ValueError, match="must not overlap"):
        load_paired_a_task(task_dir)

    # Cargo target outside tests/<name>.rs rejected
    bad_rs = json.loads(json.dumps(orig))
    bad_rs["language"] = "rust"
    bad_rs["a1"]["repro_target_path"] = "src/repro.rs"
    bad_rs["a1"]["repro_test_command"] = ["cargo", "test"]
    bad_rs["a1"]["repro_test_selector"] = "src/repro.rs::test_repro"
    meta_path.write_text(json.dumps(bad_rs), encoding="utf-8")
    with pytest.raises(ValueError, match="tests/<name>.rs"):
        load_paired_a_task(task_dir)

    # Language vs command mismatch rejected (e.g. python task with `go test`)
    bad_cmd = json.loads(json.dumps(orig))
    bad_cmd["a1"]["repro_test_command"] = ["go", "test"]
    meta_path.write_text(json.dumps(bad_cmd), encoding="utf-8")
    with pytest.raises(ValueError, match="incompatible with declared language"):
        load_paired_a_task(task_dir)

    # Go unattributed goroutine panic is rejected when require_explicit_fail=True
    from slb.track_a.a2_grader import _verify_go_test_failure
    panic_out = "=== RUN   TestRepro\npanic: background goroutine boom\n"
    st_strict, _ = _verify_go_test_failure(panic_out, "", ("pkg/repro_test.go::TestRepro",), require_explicit_fail=True)
    assert st_strict == "INCOMPLETE"

    # Go comment & string-literal stripping ignores fake declarations inside comments or strings
    from slb.v2.track_a_paired import _check_go_test_attribution
    go_ws = tmp_path / "go_attr_ws"
    (go_ws / "pkg").mkdir(parents=True)
    assert _check_go_test_attribution(go_ws, "pkg/r_test.go", "pkg/r_test.go::TestX", "package pkg\n/* func TestX(t *testing.T) {} */\n") is not None
    assert _check_go_test_attribution(go_ws, "pkg/r_test.go", "pkg/r_test.go::TestX", 'package pkg\nconst s = `func TestX(t *testing.T) {}`\n') is not None
    assert _check_go_test_attribution(go_ws, "pkg/r_test.go", "pkg/r_test.go::TestX", "package pkg\nfunc TestX(t *testing.T) {}\n") is None

    # Node 24 hookFailed XML is rejected under require_failure_not_error=True
    from slb.track_a.a2_grader import _verify_junit_xml
    node_xml = tmp_path / "node_hook.xml"
    node_xml.write_text(
        '<?xml version="1.0"?><testsuites><testcase name="probe" file="test/r.mjs">'
        '<failure type="hookFailed" message="failed running before hook">err</failure>'
        '</testcase></testsuites>',
        encoding="utf-8",
    )
    nj_status, _, _, _ = _verify_junit_xml(
        node_xml, ("test/r.mjs::probe",), workspace=None, node=True, require_failure_not_error=True,
    )
    assert nj_status == "INCOMPLETE"


def test_all_four_private_anchor_exporters_default_deny_and_empty_argv(tmp_path: Path) -> None:
    # 1. Paired Track A
    a_dir = _build_python_exec_repro_task(tmp_path)
    meta = json.loads((a_dir / "task.json").read_text(encoding="utf-8"))
    meta["private_anchor"] = True
    (a_dir / "task.json").write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(ValueError, match="private anchor"):
        export_paired_a_task(a_dir, tmp_path / "exp_a_deny", part="A1")
    assert export_paired_a_task(a_dir, tmp_path / "exp_a_ok", part="A1", allow_private_anchor=True)["a1_mode"] == "exec_repro"

    # 2. Track B Design Kernel
    assert SAMPLE_TRACK_B.is_dir(), f"Missing sample task {SAMPLE_TRACK_B}"
    b_copy = tmp_path / "priv_b"
    shutil.copytree(SAMPLE_TRACK_B, b_copy)
    bm = json.loads((b_copy / "task.json").read_text(encoding="utf-8"))
    bm["private_anchor"] = True
    (b_copy / "task.json").write_text(json.dumps(bm), encoding="utf-8")
    with pytest.raises(ValueError, match="private anchor"):
        export_design_kernel_task(b_copy, tmp_path / "exp_b_deny")
    assert export_design_kernel_task(b_copy, tmp_path / "exp_b_ok", allow_private_anchor=True)["task_id"] == bm["task_id"]

    # 3. Track C HTTP SQLite
    assert SAMPLE_TRACK_C_HTTP.is_dir(), f"Missing sample task {SAMPLE_TRACK_C_HTTP}"
    ch_copy = tmp_path / "priv_ch"
    shutil.copytree(SAMPLE_TRACK_C_HTTP, ch_copy)
    cm = json.loads((ch_copy / "task.json").read_text(encoding="utf-8"))
    cm["private_anchor"] = True
    (ch_copy / "task.json").write_text(json.dumps(cm), encoding="utf-8")
    with pytest.raises(ValueError, match="private anchor"):
        export_http_service_task(ch_copy, tmp_path / "exp_ch_deny")
    assert export_http_service_task(ch_copy, tmp_path / "exp_ch_ok", allow_private_anchor=True)["task_id"] == cm["task_id"]

    # 4. Track C Program Service
    assert SAMPLE_TRACK_C_PROG.is_dir(), f"Missing sample task {SAMPLE_TRACK_C_PROG}"
    cp_copy = tmp_path / "priv_cp"
    shutil.copytree(SAMPLE_TRACK_C_PROG, cp_copy)
    pm = json.loads((cp_copy / "task.json").read_text(encoding="utf-8"))
    pm["private_anchor"] = True
    (cp_copy / "task.json").write_text(json.dumps(pm), encoding="utf-8")
    with pytest.raises(ValueError, match="private anchor"):
        export_program_service_task(cp_copy, tmp_path / "exp_cp_deny")
    assert export_program_service_task(cp_copy, tmp_path / "exp_cp_ok", allow_private_anchor=True)["task_id"] == pm["task_id"]

    # Empty non-executable argv args (like rendered `{profile}` on Track B/A1/A2) allowed in contestant Docker cmd
    cfg = ContestantSandboxConfig(mode="docker", image="slb-contestant:2027")
    argv, _ = build_contestant_docker_run_command(
        cfg,
        ("python3", "/opt/slb-harnesses/codex_contestant.py", "--profile", ""),
        export_dir=tmp_path,
        out_dir=tmp_path,
        usage_dir=tmp_path,
    )
    assert argv[-2:] == ("--profile", "")


def test_exec_repro_dual_docker_runner_official_eligible(tmp_path: Path) -> None:
    """Prove dual-container `slb run --require-official` works end-to-end on Python exec_repro."""
    _require_docker_images("slb-multilang:2027", "slb-contestant:2027")
    docker_sb = SandboxConfig(mode="docker", image="slb-multilang:2027")
    csb = ContestantSandboxConfig(mode="docker", image="slb-contestant:2027", network_mode="none")
    staging = resolve_docker_staging_root(docker_sb)
    with tempfile.TemporaryDirectory(prefix="slb_v3_a1_tasks_", dir=staging) as td:
        py_tasks_dir = Path(td)
        py_task = _build_python_exec_repro_task(py_tasks_dir)
        ref_py = (py_task / "a1_reference_repro.py").read_text(encoding="utf-8")
        payload = json.dumps({
            "scenario_predictions": _reference_predictions(),
            "repro_test": {"path": "tests/test_slb_a1_repro.py", "content": ref_py},
        })
        solver_snippet = (
            "import pathlib, sys; "
            f"pathlib.Path(sys.argv[1]).write_text({payload!r}, encoding='utf-8')"
        )
        run_out = tmp_path / "dual_run_out"
        res = run_benchmark_suite(
            ContestantSpec(
                command_template=("python3", "-c", solver_snippet, "{output_path}"),
                model="oracle-v3-test",
                harness="inline-py",
            ),
            SuiteRunConfig(
                tasks_dir=py_tasks_dir,
                out_dir=run_out,
                tracks=("A1",),
                sandbox=docker_sb,
                contestant_sandbox=csb,
                require_official=True,
            ),
        )
        assert res["official_eligible"] is True
        assert res["tracks"]["A1"]["full_snapshot"]["micro_avg"] == 1.0
        rep_a1 = json.loads((run_out / "reports/A1/a30_py_session_close_guard.report.json").read_text(encoding="utf-8"))
        assert rep_a1["verdict"] == "PASS"
        assert rep_a1["official_eligible"] is True
        assert rep_a1["a1_mode"] == "exec_repro"


def test_exec_repro_real_go_flate_pilot_docker(tmp_path: Path) -> None:
    """Clone frozen Go `compress_flate` into tmp_path as a v3 `exec_repro` pilot and certify in Docker."""
    _require_docker_images("slb-multilang:2027")
    assert FLATE_FROZEN_TASK.is_dir(), f"Missing frozen flate task {FLATE_FROZEN_TASK}"
    docker_sb = SandboxConfig(mode="docker", image="slb-multilang:2027")

    pilot_dir = tmp_path / "a30_pilot_go_flate_exec_repro"
    shutil.copytree(FLATE_FROZEN_TASK, pilot_dir)

    scenarios = json.loads((pilot_dir / "a1_scenarios.json").read_text(encoding="utf-8"))
    scenarios.pop("state_machine_spec", None)
    (pilot_dir / "a1_scenarios.json").write_text(json.dumps(scenarios, indent=2) + "\n", encoding="utf-8")

    truth = json.loads((pilot_dir / "a1_ground_truth.json").read_text(encoding="utf-8"))
    truth = {"scenarios": truth["scenarios"]}
    (pilot_dir / "a1_ground_truth.json").write_text(json.dumps(truth, indent=2) + "\n", encoding="utf-8")

    repro_target = "flate/slb_a1_repro_test.go"
    repro_selector = f"{repro_target}::TestSLBA1ReproClosedWriter"
    ref_go = (
        "package flate\n\n"
        "import (\n"
        '\t"bytes"\n'
        '\t"testing"\n'
        ")\n\n"
        "func TestSLBA1ReproClosedWriter(t *testing.T) {\n"
        "\tvar buf bytes.Buffer\n"
        "\tw, err := NewWriter(&buf, NoCompression)\n"
        "\tif err != nil {\n"
        '\t\tt.Fatalf("NewWriter: %v", err)\n'
        "\t}\n"
        '\tif _, err := w.Write([]byte("old")); err != nil {\n'
        '\t\tt.Fatalf("Write before Close: %v", err)\n'
        "\t}\n"
        "\tif err := w.Close(); err != nil {\n"
        '\t\tt.Fatalf("Close: %v", err)\n'
        "\t}\n"
        '\tif _, err := w.Write([]byte("after")); err == nil {\n'
        '\t\tt.Fatal("expected Write after Close to fail, got nil")\n'
        "\t}\n"
        "}\n"
    )
    (pilot_dir / "a1_reference_repro_test.go").write_text(ref_go, encoding="utf-8")

    meta = json.loads((pilot_dir / "task.json").read_text(encoding="utf-8"))
    meta["task_id"] = "a30_pilot_go_flate_exec_repro"
    meta["a1"].update({
        "mode": "exec_repro",
        "repro_target_path": repro_target,
        "repro_test_command": ["go", "test"],
        "repro_test_selector": repro_selector,
        "reference_repro_path": "a1_reference_repro_test.go",
    })
    (pilot_dir / "task.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    bundle_pre = load_paired_a_task(pilot_dir)
    schema = _submission_schema(_scenario_spec(bundle_pre), a1_cfg=bundle_pre.a1)
    (pilot_dir / "a1_schema.json").write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")

    # Certify A1 in Docker (Base=FAIL, Fixed=PASS, Neutral=FAIL, cheat=REJECT)!
    from slb.v2.track_a_paired import _certify_a1
    cert_a1 = _certify_a1(load_paired_a_task(pilot_dir), sandbox=docker_sb)
    assert cert_a1["verified"] is True, cert_a1
    assert cert_a1["probe_verdicts"]["source_hash_cheat"] == ["FAIL", "A1_REPRO_CHEAT_DETECTED"]

    # Grade via CLI `slb grade --track A1 --sandbox docker` -> PASS + official_eligible=True + passes scoring.py!
    sub_file = tmp_path / "flate_a1_sub.json"
    sub_file.write_text(json.dumps({
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        "repro_test": {"path": repro_target, "content": ref_go},
    }), encoding="utf-8")
    out_report = tmp_path / "flate_a1.report.json"
    rc = cli_main([
        "grade", "--track", "A1", "--task", str(pilot_dir),
        "--candidate", str(sub_file),
        "--sandbox", "docker", "--docker-image", "slb-multilang:2027",
        "--out", str(out_report),
    ])
    assert rc == 0
    rep = json.loads(out_report.read_text(encoding="utf-8"))
    assert rep["verdict"] == "PASS"
    assert rep["official_eligible"] is True
    assert rep["a1_mode"] == "exec_repro"
    _validate_report(rep, 0)
