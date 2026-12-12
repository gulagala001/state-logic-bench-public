"""Exercise modern v2 dispatch through the public CLI and local suite runner."""

from __future__ import annotations

import copy
import json
import shutil
import sys
from pathlib import Path

import pytest

from slb.cli import main as cli_main
from slb.snapshot import compute_submission_sha256, compute_task_content_sha256

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
V2 = EXAMPLES / "tasks_v2_1"
KERNEL = V2 / "b21_meeting_room_booking_arbiter"
HTTP = V2 / "c21_collab_task_board_service"
PAIRED = V2 / "a21_oss_redis_async_discard_close"
KERNEL_REFERENCE = KERNEL / "references" / "reference_indexed.py"
HTTP_REFERENCE = HTTP / "reference" / "server.py"
A2_REFERENCE = PAIRED / "ground_truth.patch"
HTTP_PROFILES = ("functional", "concurrent", "crash_recovery")


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _cli_json(capsys, *args, expected_rc=0):
    rc = cli_main(list(map(str, args)))
    captured = capsys.readouterr()
    assert rc == expected_rc, captured
    return json.loads(captured.out), captured.err


def _cli_usage_error(capsys, *args, mentions):
    assert cli_main(list(map(str, args))) == 2
    captured = capsys.readouterr()
    assert not captured.out
    for term in mentions:
        assert term in captured.err, captured.err


def _grade(capsys, reports, task, candidate, *options, expected_rc=0):
    destination = reports / f"{len(list(reports.glob('*.json')))}.json"
    report, _ = _cli_json(
        capsys, "grade", "--task", task, "--candidate", candidate,
        "--out", destination, "--fail-on-non-pass", *options, expected_rc=expected_rc,
    )
    assert _read_json(destination) == report
    assert report["task_id"] == task.name
    assert report["task_format"] == _read_json(task / "task.json")["task_format"]
    assert report["content_sha256"] == compute_task_content_sha256(task)
    return destination, report


@pytest.fixture
def mixed_task_root(tmp_path):
    root = tmp_path / "bank"
    for task in (KERNEL, HTTP, PAIRED):
        shutil.copytree(task, root / task.name)
    return root


@pytest.fixture
def a1_reference(tmp_path):
    truth = _read_json(PAIRED / "a1_ground_truth.json")
    machine = truth["state_machine"]
    return _write_json(tmp_path / "a1_reference.json", {
        "scenario_predictions": {
            sid: {
                "observed_outcome": expected["base_outcome"],
                "violates_contract": expected["violates_contract"],
            }
            for sid, expected in truth["scenarios"].items()
        },
        **{
            field: [aliases[0] for aliases in truth[field].values()]
            for field in ("state_carriers", "affected_entrypoints")
        },
        "reconstructed_state_machine": {
            "entity": machine["entity"],
            "states": machine["required_states"],
            "transitions": copy.deepcopy(machine["required_transitions"]),
            "broken_invariant": machine["broken_invariant"],
        },
    })


def _assert_public_export(dest: Path, track: str, task: Path):
    public = _read_json(dest / "task_public.json")
    assert (public["task_id"], public["track"]) == (task.name, track)
    names = {p.name for p in dest.iterdir()}
    if task == KERNEL:
        assert names == {"task_public.json", "prompt.md", "contract.py", "solution.py"}
        assert (dest / "solution.py").read_bytes() == (task / "solution_starter.py").read_bytes()
        assert not ({"design_kernel_spec", "private_anchor"} & public.keys())
    elif task == HTTP:
        assert names == {"task_public.json", "intent.md", "server.py"}
        assert (dest / "server.py").read_bytes() == (task / "starter" / "server.py").read_bytes()
        assert public["required_profiles"] == list(HTTP_PROFILES)
        assert not ({"http_service_spec", "private_anchor"} & public.keys())
    else:
        assert task == PAIRED
        assert public["part"] == track
        assert public["base_commit"] == _read_json(task / "task.json")["base_commit"]
        assert not ({"a1", "a2", "provenance", "repo_bare_path"} & public.keys())
        expected = {"task_public.json", "workspace", f"{track.lower()}_prompt.md"}
        if track == "A1":
            expected |= {"a1_scenarios.json", "a1_schema.json"}
        assert names == expected
        assert not (dest / "workspace" / ".git").exists()
        if track == "A1":
            raw_scenarios = (dest / "a1_scenarios.json").read_text(encoding="utf-8")
            assert json.loads(raw_scenarios) == _read_json(task / "a1_scenarios.json")
            for private_key in ("base_outcome", "fixed_outcome", "violates_contract"):
                assert f'"{private_key}"' not in raw_scenarios


@pytest.mark.parametrize(("track", "task"), [("B", KERNEL), ("C", HTTP), ("A1", PAIRED), ("A2", PAIRED)])
def test_cli_explicit_v2_export(tmp_path, capsys, track, task):
    manifest, _ = _cli_json(capsys, "export", "--task", task, "--track", track, "--out", tmp_path)
    dest = tmp_path / task.name
    assert Path(manifest["export_dir"]) == dest
    _assert_public_export(dest, track, task)


def test_cli_mixed_batch_export_is_leak_free_and_filters_by_track(tmp_path, capsys, mixed_task_root):
    out = tmp_path / "public"
    batch, note = _cli_json(capsys, "export", "--task", mixed_task_root, "--out", out)
    assert "--track A1" in note and "--track A2" in note
    expected = {task.name: (track, task) for track, task in (("B", KERNEL), ("C", HTTP))}
    manifests = {m["task_id"]: m for m in batch["exported"]}
    assert set(manifests) == set(expected) == {p.name for p in out.iterdir()}
    for task_id, (track, task) in expected.items():
        dest = out / task_id
        assert Path(manifests[task_id]["export_dir"]) == dest
        _assert_public_export(dest, track, task)

    for track in ("A1", "A2"):
        part_out = tmp_path / track
        manifest, _ = _cli_json(
            capsys, "export", "--task", mixed_task_root, "--track", track, "--out", part_out,
        )
        dest = part_out / PAIRED.name
        assert Path(manifest["export_dir"]) == dest
        assert {p.name for p in part_out.iterdir()} == {PAIRED.name}
        _assert_public_export(dest, track, PAIRED)


def test_cli_export_preflights_collisions_across_formats(tmp_path, capsys, mixed_task_root):
    out = tmp_path / "public"
    occupied = out / HTTP.name / "keep.txt"
    occupied.parent.mkdir(parents=True)
    occupied.write_text("keep", encoding="utf-8")
    _cli_usage_error(capsys, "export", "--task", mixed_task_root, "--out", out, mentions=(HTTP.name,))
    assert set(out.rglob("*")) == {occupied.parent, occupied}
    assert occupied.read_text(encoding="utf-8") == "keep"


def test_cli_v2_usage_errors_do_not_write_artifacts(tmp_path, capsys, a1_reference):
    out = tmp_path / "out"
    _cli_usage_error(capsys, "export", "--task", PAIRED, "--out", out, mentions=("--track A1", "--track A2"))
    _cli_usage_error(capsys, "export", "--task", HTTP, "--lang", "go", "--out", out, mentions=("python",))
    for task, candidate, options, mentions in (
        (PAIRED, a1_reference, (), ("--track A1", "--track A2")),
        (KERNEL, KERNEL_REFERENCE, ("--track", "C"), ("--track C",)),
        (KERNEL, KERNEL_REFERENCE, ("--profile", "functional"), ("--profile",)),
        (PAIRED, a1_reference, ("--track", "A1", "--sandbox", "docker"), ("--sandbox docker",)),
    ):
        _cli_usage_error(
            capsys, "grade", "--task", task, "--candidate", candidate, "--out", out,
            *options, mentions=mentions,
        )
    assert not out.exists()


def test_cli_grades_v2_and_summarizes_individual_and_joint_scores(tmp_path, capsys, a1_reference):
    reports = tmp_path / "reports"
    b_path, kernel = _grade(capsys, reports, KERNEL, KERNEL_REFERENCE, "--track", "B")
    assert (kernel["track"], kernel["verdict"], kernel["score"]) == ("B", "PASS", 1), kernel
    assert kernel["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    assert len(kernel["stats"]["gates"]) == 4
    assert all(gate["passed"] for gate in kernel["stats"]["gates"].values())

    http_paths = []
    for profile in HTTP_PROFILES:
        candidate = HTTP_REFERENCE.parent if profile == "functional" else HTTP_REFERENCE
        path, http = _grade(capsys, reports, HTTP, candidate, "--track", "C", "--profile", profile)
        http_paths.append(path)
        assert (http["track"], http["verdict"], http["score"]) == ("C", "PASS", 1), http
        assert http["http_profile"] == profile
        assert http["submission_sha256"] == compute_submission_sha256(HTTP_REFERENCE)
        assert http["profile"] == ("sequential" if profile == "functional" else profile)
        assert http["coverage"] and http["details"]["checkpoints"]
        assert http["official_eligible"] is False

    # Mixing incompatible Track C profile modes fails closed.
    legacy_report_path = _write_json(tmp_path / "legacy_track_c.json", {
        "task_id": "legacy_stdio_sample", "track": "C", "profile": "sequential",
        "origin_date": "2026-11-21", "family": "authentication",
        "verdict": "PASS", "termination_reason": "COMPLETED", "coverage": ["SAMPLED(1)"],
    })
    _cli_usage_error(
        capsys, "summarize", "--reports", legacy_report_path, http_paths[0],
        mentions=("Cannot mix multiple Track C profiles", "functional", "sequential"),
    )

    a1_path, a1 = _grade(capsys, reports, PAIRED, a1_reference, "--track", "A1")
    a2_path, a2 = _grade(capsys, reports, PAIRED, A2_REFERENCE, "--track", "A2")
    assert (a1["track"], a1["verdict"], a1["score"]) == ("A1", "PASS", 1), a1
    assert (a2["track"], a2["verdict"], a2["score"]) == ("A2", "PASS", 1), a2
    assert a1["content_sha256"] == a2["content_sha256"]

    summary_path = tmp_path / "summary.json"
    summary, _ = _cli_json(
        capsys, "summarize", "--reports", reports, "--track-a-joint", "--track-c-joint",
        "--knowledge-cutoff", "2026-11-20", "--out", summary_path,
    )
    assert _read_json(summary_path) == summary
    assert summary["total_reports"] == 6
    for track, task in (("A", PAIRED), ("A1", PAIRED), ("A2", PAIRED), ("B", KERNEL), ("C", HTTP)):
        track_summary = summary["tracks"][track]
        assert track_summary["full_snapshot"]["task_ids"] == [task.name]
        assert track_summary["full_snapshot"]["family_macro_avg"] == 1.0
        expected_post = [] if task == PAIRED else [task.name]
        assert track_summary["post_cutoff"]["task_ids"] == expected_post
    joint_a = summary["tracks"]["A"]
    assert joint_a["aggregation_mode"] == "joint_all_parts"
    assert joint_a["required_parts"] == ["A1", "A2"]
    assert joint_a["by_part"] == {part: summary["tracks"][part] for part in ("A1", "A2")}
    paired_entry = joint_a["families"][0]["tasks"][0]
    assert (paired_entry["a1_verdict"], paired_entry["a2_verdict"], paired_entry["joint_pass"]) == (
        "PASS", "PASS", True,
    )
    joint_c = summary["tracks"]["C"]
    assert joint_c["aggregation_mode"] == "joint_all_profiles"
    assert set(joint_c["by_profile"]) == {"sequential", "concurrent", "crash_recovery"}
    task_entry = joint_c["families"][0]["tasks"][0]
    assert {detail["http_profile"] for detail in task_entry["profiles"].values()} == set(HTTP_PROFILES)

    _cli_usage_error(
        capsys, "summarize", "--reports", b_path, a1_path, *http_paths,
        "--track-a-joint", "--track-c-joint", mentions=("missing", "A2"),
    )
    bad_submission = _read_json(a1_reference)
    prediction = next(iter(bad_submission["scenario_predictions"].values()))
    prediction["violates_contract"] = not prediction["violates_contract"]
    bad_candidate = _write_json(tmp_path / "wrong_a1.json", bad_submission)
    bad_path, bad = _grade(capsys, reports, PAIRED, bad_candidate, "--track", "A1", expected_rc=1)
    assert bad["verdict"] == "FAIL", bad
    vetoed, _ = _cli_json(capsys, "summarize", "--reports", bad_path, a2_path, "--track-a-joint")
    assert vetoed["tracks"]["A"]["full_snapshot"]["family_macro_avg"] == 0.0
    assert vetoed["tracks"]["A"]["full_snapshot"]["verdict_counts"]["FAIL"] == 1
    vetoed_entry = vetoed["tracks"]["A"]["families"][0]["tasks"][0]
    assert (vetoed_entry["a1_verdict"], vetoed_entry["a2_verdict"], vetoed_entry["joint_pass"]) == (
        "FAIL", "PASS", False,
    )
    assert vetoed["tracks"]["A2"]["full_snapshot"]["family_macro_avg"] == 1.0


def test_cli_verify_paired_ground_truth(capsys):
    report, _ = _cli_json(capsys, "verify-a-gt", "--task", PAIRED)
    assert report["task_id"] == PAIRED.name
    assert report["verified"] and report["a1_certified"] and report["a2_certified"], report


def test_cli_run_v2_and_reuses_only_content_bound_cache(tmp_path, capsys, a1_reference):
    out = tmp_path / "run"
    harness = tmp_path / "fixture_harness.py"
    calls = tmp_path / "calls.txt"
    cases = {
        ("B", KERNEL.name): (KERNEL_REFERENCE, "prompt.md", "solution.py", ""),
        ("C", HTTP.name): (HTTP_REFERENCE, "intent.md", "server.py", "functional"),
        ("A1", PAIRED.name): (a1_reference, "a1_prompt.md", "a1_submission.json", ""),
        ("A2", PAIRED.name): (A2_REFERENCE, "a2_prompt.md", "candidate.patch", ""),
    }
    paths = {key: (str(candidate), *rest) for key, (candidate, *rest) in cases.items()}
    harness.write_text(
        f"CASES = {paths!r}\nCALLS = {str(calls)!r}\n" + """import json
import os
import shutil
import sys
from pathlib import Path

export, output, prompt, work = map(Path, sys.argv[1:5])
track, task_id, profile = sys.argv[5:]
source, prompt_name, output_name, expected_profile = CASES[track, task_id]
assert Path.cwd() == export == Path(os.environ["SLB_EXPORT_DIR"])
assert output == Path(os.environ["SLB_OUTPUT_PATH"]) == work / output_name
assert prompt == export / prompt_name and prompt.read_text(encoding="utf-8").strip()
assert profile == os.environ["SLB_PROFILE"] == expected_profile
assert (track, task_id) == (os.environ["SLB_TRACK"], os.environ["SLB_TASK_ID"])
public = json.loads((export / "task_public.json").read_text(encoding="utf-8"))
assert (public["track"], public["task_id"]) == (track, task_id)
shutil.copyfile(source, output)
with open(CALLS, "a", encoding="utf-8") as log:
    print(track, task_id, file=log)
""",
        encoding="utf-8",
    )
    cmd = [sys.executable, str(harness), "{export_dir}", "{output_path}", "{prompt_file}",
           "{work_dir}", "{track}", "{task_id}", "{profile}"]
    args = (
        "run", "--tasks-dir", V2, "--out", out, "--tracks", "B", "C", "A1", "A2",
        "--tasks", KERNEL.name, HTTP.name, PAIRED.name,
        "--profile", "functional", "--sandbox", "local", "--contestant-cmd", json.dumps(cmd),
        "--model", "fixture-model", "--harness", "fixture-copy", "--timeout-seconds", "15", "--quiet",
    )
    initial, _ = _cli_json(capsys, *args)
    assert initial == _read_json(out / "summary.json")
    assert (out / "summary.md").is_file()
    assert initial["total_reports"] == len(cases)
    for track in ("B", "C", "A1", "A2"):
        assert initial["tracks"][track]["full_snapshot"]["family_macro_avg"] == 1.0
    assert initial["runner_stats"]["scheduled_items"] == len(cases)
    assert initial["runner_stats"]["executed_items"] == len(cases)
    assert initial["runner_stats"]["cache_hits"] == 0
    assert initial["runner_stats"]["runner_isolation_mode"] == "local_host_runner"

    actual_reports = {
        (report["track"], report["task_id"]): (path, report)
        for path in (out / "reports").rglob("*.report.json")
        for report in (_read_json(path),)
    }
    assert set(actual_reports) == set(cases)
    for (track, task_id), (path, report) in actual_reports.items():
        task = V2 / task_id
        _assert_public_export(out / "exports" / path.parent.name / task_id, track, task)
        artifact = out / "submissions" / path.parent.name / task_id / cases[track, task_id][2]
        assert artifact.read_bytes() == cases[track, task_id][0].read_bytes()
        assert (report["verdict"], report["score"], report["official_eligible"]) == ("PASS", 1, False), report
        assert path.parent.name == ("C_functional" if track == "C" else track)
        assert report["task_format"] == _read_json(task / "task.json")["task_format"]
        assert report["runner_meta"]["cached"] is False
        assert report["content_sha256"] == compute_task_content_sha256(task)
    http = actual_reports["C", HTTP.name][1]
    assert (http["profile"], http["http_profile"]) == ("sequential", "functional")
    original_calls = calls.read_text(encoding="utf-8").splitlines()
    assert sorted(original_calls) == sorted(f"{track} {task_id}" for track, task_id in cases)

    reused, _ = _cli_json(capsys, *args)
    assert reused["tracks"] == initial["tracks"]
    assert reused["runner_stats"]["executed_items"] == 0
    assert reused["runner_stats"]["cache_hits"] == len(cases)
    assert calls.read_text(encoding="utf-8").splitlines() == original_calls

    path, original = actual_reports["B", KERNEL.name]
    _write_json(path, {**original, "content_sha256": "0" * 64})
    updated, _ = _cli_json(capsys, *args)
    assert updated["runner_stats"]["executed_items"] == 1
    assert updated["runner_stats"]["cache_hits"] == len(cases) - 1
    assert calls.read_text(encoding="utf-8").splitlines() == [*original_calls, f"B {KERNEL.name}"]
    fresh = _read_json(path)
    assert fresh["verdict"] == "PASS", fresh
    assert fresh["content_sha256"] == original["content_sha256"]


def test_direct_c_grades_cannot_pool_independently_passing_programs(tmp_path, capsys):
    task = EXAMPLES / "tasks_v3_1/c31_py_workspace_change_review"
    paths = []
    for profile, ref in zip(HTTP_PROFILES, ("reference_a", "reference_b", "reference_b"), strict=True):
        path, report = _grade(capsys, tmp_path, task, task / ref, "--profile", profile)
        assert report["verdict"] == "PASS"
        assert report["submission_sha256"] == compute_submission_sha256(task / ref)
        paths.append(path)
    args = ("summarize", "--reports", *paths, "--track-c-joint", "--require-content-digest")
    _cli_usage_error(capsys, *args, mentions=("submission_sha256",))

    # Removing all bindings cannot turn new grades into unbound historical reports.
    for path in paths:
        report = _read_json(path)
        del report["submission_sha256"]
        _write_json(path, report)
    _cli_usage_error(capsys, *args, mentions=("submission_sha256",))


def test_joint_run_uses_one_c_submission_and_recovers_missing_grades(tmp_path, capsys):
    from slb.profile import build_capability_profile
    from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, summarize_reports

    calls = tmp_path / "calls"
    out = tmp_path / "joint"
    code = (
        "import pathlib,shutil,sys; "
        "pathlib.Path(sys.argv[1]).open('a').write('x'); "
        "shutil.copyfile(sys.argv[2],sys.argv[3])"
    )
    cmd = [sys.executable, "-c", code, str(calls), str(HTTP_REFERENCE), "{output_path}"]
    args = (
        "run", "--tasks-dir", V2, "--out", out, "--tracks", "C", "--tasks", HTTP.name,
        "--sandbox", "local", "--contestant-cmd", json.dumps(cmd), "--quiet",
        "--model", "fixture", "--harness", "copy", "--track-c-joint",
    )
    initial, _ = _cli_json(capsys, *args)
    assert initial["runner_stats"]["executed_items"] == 1
    assert initial["total_reports"] == 3
    assert initial["tracks"]["C"]["full_snapshot"]["verdict_counts"]["PASS"] == 1
    files = [out / "reports" / f"C_{p}" / f"{HTTP.name}.report.json" for p in HTTP_PROFILES]
    reports = [_read_json(path) for path in files]
    assert len({r["submission_sha256"] for r in reports}) == 1
    assert sum("contestant_wall_seconds" in r["runner_meta"] for r in reports) == 1
    assert all(r["official_eligible"] is False for r in reports)
    assert [r["profile"] for r in reports] == list(DEFAULT_TRACK_C_JOINT_PROFILES)
    reports[1]["submission_sha256"] = "f" * 64
    with pytest.raises(ValueError, match="submission_sha256"):
        summarize_reports(reports, track_c_joint_profiles=DEFAULT_TRACK_C_JOINT_PROFILES)
    _write_json(files[1], reports[1])
    with pytest.raises(ValueError, match="submission_sha256"):
        build_capability_profile([out])
    del reports[1]["submission_sha256"]
    with pytest.raises(ValueError, match="submission_sha256"):
        summarize_reports(reports, track_c_joint_profiles=DEFAULT_TRACK_C_JOINT_PROFILES)
    files[2].unlink()
    replay, _ = _cli_json(capsys, *args)
    assert replay["runner_stats"]["executed_items"] == 0
    assert calls.read_text() == "x"
    assert len({_read_json(p)["submission_sha256"] for p in files}) == 1
    (out / "submissions/C_functional" / HTTP.name / "server.py").write_text("pass\n")
    _cli_usage_error(capsys, *args, mentions=["submission changed"])
    assert calls.read_text() == "x"


def test_joint_profiles_never_execute_failed_contestant_output(tmp_path, capsys):
    out = tmp_path / "joint"
    cmd = [sys.executable, "-c", "import sys,shutil; shutil.copyfile(sys.argv[1],sys.argv[2]);sys.exit(42)",
           str(HTTP_REFERENCE), "{output_path}"]
    args = (
        "run", "--tasks-dir", V2, "--out", out, "--tracks", "C", "--tasks", HTTP.name,
        "--sandbox", "local", "--contestant-cmd", json.dumps(cmd), "--quiet",
        "--model", "fixture", "--harness", "failed", "--track-c-joint",
    )
    _cli_usage_error(capsys, *args, "--profile", "concurrent", mentions=["functional"])
    _cli_usage_error(capsys, *args, "--track-a-joint", mentions=["A1", "A2"])
    summary, _ = _cli_json(capsys, *args)
    assert summary["runner_stats"]["executed_items"] == 1
    assert summary["total_reports"] == 3
    for report in (out / "reports").rglob("*.report.json"):
        rep = _read_json(report)
        assert rep["verdict"] == "INCONCLUSIVE" and rep["termination_reason"] == "INFRA_ERROR"
        assert rep["coverage"] == []
        assert rep["official_eligible"] is False


def test_pinned_git_tree_uses_one_binary_safe_batch(tmp_path, monkeypatch):
    import hashlib
    import subprocess

    from slb.track_a import a2_grader

    repo = tmp_path / "upstream"
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    subprocess.run([*git, "init", "-q"], check=True)
    files = {
        ".gitattributes": b"*.txt export-ignore\n",
        "with space.txt": b"\n\x00\xffblob 4\n",
        "empty": b"",
        "same bytes": b"",
        "script": b"#!/bin/sh\n",
    }
    for name, data in files.items():
        (repo / name).write_bytes(data)
    (repo / "script").chmod(0o755)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "-c", "user.name=fixture", "-c", "user.email=test@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "base"], check=True)
    oid = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    run = subprocess.run
    batches = []

    def record(cmd, **kwargs):
        if "cat-file" in cmd and "--batch" in cmd:
            batches.append(kwargs["input"])
        return run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", record)
    dest = tmp_path / "checkout"
    inventory = a2_grader._extract_base_commit_to_dir(repo, oid, dest)
    assert len(batches) == 1 and len(batches[0].splitlines()) == len(files)
    assert inventory == {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    assert (dest / "script").stat().st_mode & 0o111
    assert not (dest / "with space.txt").stat().st_mode & 0o111
    assert {p.name: p.read_bytes() for p in dest.iterdir()} == files

    def truncate(cmd, **kwargs):
        result = run(cmd, **kwargs)
        if "--batch" in cmd:
            stream = kwargs["stdout"]
            stream.truncate(stream.tell() - 1)
        return result

    monkeypatch.setattr(subprocess, "run", truncate)
    with pytest.raises(RuntimeError, match="Truncated git blob"):
        a2_grader._extract_base_commit_to_dir(repo, oid, tmp_path / "incomplete")
