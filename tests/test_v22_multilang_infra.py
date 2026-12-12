"""Unit tests for v2.2 multi-language infrastructure (Track A/B/C)."""

from __future__ import annotations

from pathlib import Path

from slb.design_kernels.process_bridge import ProcessSession
from slb.track_a.a2_grader import (
    _is_cargo_test_command,
    _is_go_test_command,
    _is_node_test_command,
    _resolve_test_cmd,
    _verify_cargo_test_output,
    _verify_go_test_failure,
    _verify_go_test_output,
)


def test_resolve_multilang_a2_test_commands(tmp_path: Path):
    junit = tmp_path / "junit.xml"

    node_cmd = _resolve_test_cmd(
        ["node", "--test"],
        ["test/a.test.ts::case_one", "test/a.test.ts::case_two"],
        junit_xml_path=junit,
    )
    assert _is_node_test_command(["node", "--test"])
    assert "--test-reporter=junit" in node_cmd
    assert f"--test-reporter-destination={junit}" in node_cmd
    assert "--test-name-pattern=^(?:case_one|case_two)$" in node_cmd
    assert node_cmd[-1] == "test/a.test.ts"

    cargo_cmd = _resolve_test_cmd(
        ["cargo", "test"],
        ["tests/sync.rs::test_alpha", "tests/sync.rs::test_beta"],
    )
    assert _is_cargo_test_command(["cargo", "test"])
    assert "--offline" in cargo_cmd
    assert "--test" in cargo_cmd and "sync" in cargo_cmd
    assert cargo_cmd[-4:] == ["--", "test_alpha", "test_beta", "--exact"]

    go_cmd = _resolve_test_cmd(
        ["go", "test"],
        ["pkg/pool_test.go::TestClose", "pkg/pool_test.go::TestReuse"],
    )
    assert _is_go_test_command(["go", "test"])
    assert "-v" in go_cmd and "-count=1" in go_cmd
    assert "-run" in go_cmd and "^(?:TestClose|TestReuse)$" in go_cmd
    assert go_cmd[-1] == "./pkg"


def test_verify_cargo_and_go_anti_skip_parsers():
    cargo_out = "running 2 tests\ntest test_alpha ... ok\ntest test_beta ... ok\ntest result: ok. 2 passed;\n"
    assert _verify_cargo_test_output(cargo_out, ["tests/sync.rs::test_alpha", "tests/sync.rs::test_beta"])[0] == "VERIFIED_PASS"
    assert _verify_cargo_test_output(cargo_out, ["tests/sync.rs::test_alpha", "tests/sync.rs::test_missing"])[0] == "INCOMPLETE"

    go_out = "=== RUN   TestClose\n--- PASS: TestClose (0.01s)\nPASS\nok  \tpkg\t0.02s\n"
    assert _verify_go_test_output(go_out, ["pkg/pool_test.go::TestClose"])[0] == "VERIFIED_PASS"
    assert _verify_go_test_output(go_out, ["pkg/pool_test.go::TestClose", "pkg/pool_test.go::TestMissing"])[0] == "INCOMPLETE"

    # Go failure anti-false-positive checks: build / TestMain crash without test execution must be INCOMPLETE.
    assert _verify_go_test_failure("FAIL\tpkg [build failed]\n", "syntax error", ["pkg/pool_test.go::TestClose"])[0] == "INCOMPLETE"
    assert _verify_go_test_failure("setup failed\nFAIL\tpkg\t0.001s\n", "", ["pkg/pool_test.go::TestClose"])[0] == "INCOMPLETE"
    assert _verify_go_test_failure(
        "=== RUN   TestClose\n--- FAIL: TestClose (0.00s)\nFAIL\n", "", ["pkg/pool_test.go::TestClose"]
    )[0] == "VERIFIED_FAIL"
    assert _verify_go_test_failure(
        "=== RUN   TestClose\npanic: boom\n", "", ["pkg/pool_test.go::TestClose"]
    )[0] == "VERIFIED_FAIL"
    assert _verify_go_test_failure(
        "=== RUN   TestOther\n--- FAIL: TestOther (0.00s)\nFAIL\n", "", ["pkg/pool_test.go::TestClose"]
    )[0] == "INCOMPLETE"


def test_process_bridge_roundtrip_with_node(tmp_path: Path):
    script = tmp_path / "echo_bridge.ts"
    script.write_text(
        'import readline from "node:readline";\n'
        'const rl = readline.createInterface({ input: process.stdin });\n'
        'rl.on("line", (line: string) => {\n'
        '  const req: { x: number } = JSON.parse(line);\n'
        '  process.stdout.write(JSON.stringify({ ok: true, doubled: req.x * 2 }) + "\\n");\n'
        '});\n',
        encoding="utf-8",
    )
    with ProcessSession(["node", str(script)], cwd=tmp_path) as sess:
        assert sess.call({"x": 21}) == {"ok": True, "doubled": 42}
        assert sess.call({"x": 7}) == {"ok": True, "doubled": 14}


def test_dsh_contestant_supports_multilang_track_b_and_v2_cli_daemon(tmp_path: Path):
    import importlib.util

    harness_path = Path(__file__).resolve().parents[1] / "examples" / "harnesses" / "dsh_contestant.py"
    spec = importlib.util.spec_from_file_location("slb_dsh_contestant_test", harness_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    # 1) Rust Track B public export -> collects src/lib.rs
    from slb.v2.track_b_kernel import export_design_kernel_task
    rs_task_src = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_2" / "b22_rs_segmented_log_compactor"
    rs_exp = Path(export_design_kernel_task(rs_task_src, tmp_path / "exp_rs")["export_dir"])
    t_rs = mod._prepare_task(rs_exp, "B", None)
    assert t_rs.language == "rust"
    assert "src/lib.rs" in t_rs.prompt
    rs_out = mod._prepare_output(tmp_path / "sub_rs" / "solution.rs")
    assert mod._collect_submission(t_rs, rs_out, "") == 0
    assert rs_out.is_file() and len(rs_out.read_text(encoding="utf-8")) > 20

    # 2) Go v2_cli_daemon public export -> collects multi-file directory without intent.md/task_public.json/target
    from slb.v2.track_c_program import export_program_service_task
    go_task_src = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_2" / "c22_go_fenced_cron_supervisor"
    go_exp = tmp_path / "exp_go_c" / "c22_go_fenced_cron_supervisor"
    export_program_service_task(go_task_src, go_exp)
    (go_exp / "target").mkdir()
    (go_exp / "target" / "ignored.bin").write_bytes(b"junk")
    t_go = mod._prepare_task(go_exp, "C", "functional")
    assert t_go.language == "go"
    assert "intent.md" in t_go.prompt
    go_out = mod._prepare_output(tmp_path / "sub_go_c" / "workspace")
    assert mod._collect_submission(t_go, go_out, "") == 0
    assert go_out.is_dir()
    assert (go_out / "go.mod").is_file()
    assert not (go_out / "intent.md").exists()
    assert not (go_out / "task_public.json").exists()
    assert not (go_out / "target").exists()
