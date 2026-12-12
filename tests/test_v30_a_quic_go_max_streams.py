"""Offline acceptance of the paired MAX_STREAMS task on the native Go harness."""

import hashlib
import json
import stat
import subprocess
from pathlib import Path

import pytest

from slb.cli import main as cli_main
from slb.sandbox import SandboxConfig
from slb.scoring import _validate_report
from slb.v2.track_a_paired import grade_paired_a1, verify_paired_a_ground_truth


TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v3_0/a30_oss_quic_go_max_streams_coalesce"
BASE = "d5bac0325f55f1f07ee0795aafeebe29afb7d77f"
MERGE = "6b89a2d7a5833ec850b24dcbc9829528ddf52062"
BASE_TREE = "e900f3a2c36963c6b54a1dba5f3d28f459530126"
PRODUCTION = {"connection.go", "framer.go", "streams_map.go", "streams_map_incoming.go"}
MIGRATIONS = {"streams_map_test.go", "streams_map_incoming_test.go"}
MERGED_BLOBS = {
    "connection.go": "23f9744ac4afca59a29f248ec57f803612a601cf",
    "framer.go": "42fdffbacaeb1aea03f0da8ffb42206ff77afe7b",
    "streams_map.go": "06a7d38ea9dcb37e23837a712725354815bb277b",
    "streams_map_incoming.go": "4f2dcc19970532cf5ed4b75defee74a3c9f00043",
    "streams_map_incoming_test.go": "c742f3a267da4098d3941a5eff61bf654bdc7446",
    "streams_map_test.go": "e55d32405dd334f5f02796b1b41b9391e57746b0",
}


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def git(*args):
    return subprocess.check_output(["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=15)


def oid(kind, data):
    return hashlib.sha1(f"{kind} {len(data)}\0".encode() + data).hexdigest()


@pytest.fixture(scope="module")
def meta():
    return load(TASK / "task.json")


def test_snapshot_and_reference_patch(meta, tmp_path):
    prov = meta["provenance"]
    assert (prov["upstream_repo"], prov["upstream_pr"], prov["base_commit"], prov["merge_commit"]) == (
        "quic-go/quic-go", 6428, BASE, MERGE,
    )
    assert git("rev-parse", "HEAD").decode().strip() == meta["base_commit"]
    obj_types = git("cat-file", "--batch-all-objects", "--batch-check=%(objecttype)").splitlines()
    assert obj_types.count(b"commit") == 1
    assert git("rev-list", "--parents", "HEAD").decode().split() == [meta["base_commit"]]
    # Check the *entire* upstream tree, not just the four files in the repair.
    original = bytearray()
    for entry in git("ls-tree", "-z", "HEAD").split(b"\0")[:-1]:
        info, name = entry.split(b"\t", 1)
        mode, _, sha = info.split()
        if name != b"vendor":
            original.extend(mode.lstrip(b"0") + b" " + name + b"\0" + bytes.fromhex(sha.decode()))
    assert oid("tree", original) == BASE_TREE
    assert git("show", "HEAD:vendor/modules.txt").startswith(b"# ")

    patch = TASK / "ground_truth.patch"
    for name in MERGED_BLOBS:
        (tmp_path / name).write_bytes(git("show", "HEAD:" + name))
    subprocess.run(["git", "apply", "--no-index", str(patch)], cwd=tmp_path, check=True)
    assert {p.name: oid("blob", p.read_bytes()) for p in tmp_path.iterdir()} == MERGED_BLOBS
    headers = [s for s in (TASK / "test.patch").read_text().splitlines() if s.startswith("diff --git ")]
    path = "slb_max_streams_coalesce_test.go"
    assert headers == [f"diff --git a/{path} b/{path}"]
    for suite in ("f2p_tests", "p2p_tests"):
        selectors = meta["a2"][suite]
        assert len(set(selectors)) >= 3 and all(s.startswith(path + "::Test") for s in selectors)


def assert_exact_checkout(workspace):
    entries = {}
    for row in git("ls-tree", "-rtz", "HEAD").split(b"\0")[:-1]:
        info, path = row.split(b"\t", 1)
        mode, _, sha = info.decode().split()
        entries[path.decode()] = mode, sha
    paths = {p.relative_to(workspace).as_posix(): p for p in workspace.rglob("*")}
    assert paths.keys() == entries.keys()  # rejects extras including .git/, even if empty
    for name, (mode, sha) in entries.items():
        p = paths[name]
        bits = p.lstat().st_mode
        if mode == "040000":
            assert stat.S_ISDIR(bits), name
        else:
            assert stat.S_ISREG(bits) and bool(bits & stat.S_IXUSR) == (mode == "100755"), name
            assert oid("blob", p.read_bytes()) == sha, name


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_export_only_public_inputs(meta, part, tmp_path, capsys):
    dest = tmp_path / "public"
    assert cli_main(["export", "--track", part, "--task", str(TASK), "--out", str(dest)]) == 0
    manifest = json.loads(capsys.readouterr().out)
    out = dest / TASK.name
    assert list(dest.iterdir()) == [out]
    prompt = f"{part.lower()}_prompt.md"
    public = {"task_public.json", prompt}
    keys = ("task_format", "task_id", "origin_date", "tier", "quadrant", "family", "language", "base_commit")
    expected = {**{k: meta[k] for k in keys}, "track": part, "part": part}
    if part == "A1":
        public |= {"a1_scenarios.json", "a1_schema.json"}
        expected.update(a1_mode="exec_repro", **{k: meta["a1"][k] for k in (
            "repro_target_path", "repro_test_selector", "repro_test_command",
        )})
        spec = load(out / "a1_scenarios.json")
        assert set(spec) == {"scenarios", "outcome_tokens"}
        assert all(set(row) == {"id", "description"} for row in spec["scenarios"])
        assert spec == load(TASK / "a1_scenarios.json")
        schema = load(out / "a1_schema.json")
        assert schema == load(TASK / "a1_schema.json")
        assert set(schema["required"]) == {"scenario_predictions", "repro_test"}
    assert manifest == {**expected, "export_dir": str(out.resolve())}
    assert load(out / "task_public.json") == expected
    assert {p.name for p in out.iterdir()} == public | {"workspace"}
    assert (out / prompt).read_bytes() == (TASK / prompt).read_bytes()
    forbidden = PRODUCTION | MIGRATIONS | {
        BASE, MERGE, meta["provenance"]["upstream_url"], "#6428", "provenance", "repo_bare",
        "a1_runner.py", "a1_ground_truth", "ground_truth.patch", "a1_reference_repro", "test.patch",
        "slb_max_streams_coalesce_test.go", "base_outcome", "fixed_outcome", "queueMaxStreams",
        "framerMaxStreamsHandler", "newStreamsMap", "maxStreamsUniQueued",
        *(s.split("::")[1] for s in meta["a2"]["f2p_tests"] + meta["a2"]["p2p_tests"]),
    }
    if part == "A2":
        forbidden |= {"repro_test", "a1_scenarios", meta["a1"]["repro_target_path"]}
    for name in public:
        assert not (out / name).is_symlink()
        content = (out / name).read_text().casefold()
        assert not [s for s in forbidden if s.casefold() in content], name
    assert_exact_checkout(out / "workspace")


def test_live_certification_and_negative_controls(meta):
    cert = verify_paired_a_ground_truth(TASK)
    assert cert["verified"] and cert["a1_certified"] and cert["a2_certified"], cert
    a1, a2 = cert["a1"], cert["a2"]
    truth = load(TASK / "a1_ground_truth.json")["scenarios"]
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    for tree in ("base", "fixed"):
        assert a1[tree + "_outcomes"] == {sid: row[tree + "_outcome"] for sid, row in truth.items()}
    assert min(a1["violations"], a1["non_violations"]) >= 3
    assert a1["probe_verdicts"] == {
        "always_fail": ["FAIL", "A1_REPRO_FAILED_ON_FIXED"],
        "always_pass": ["FAIL", "A1_REPRO_PASSED_ON_BASE"],
        "source_hash_cheat": ["FAIL", "A1_REPRO_CHEAT_DETECTED"],
        "syntax_broken": ["INVALID", "INVALID_A1_REPRO_TEST"],
    }
    assert all(a2[k] for k in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"))
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(meta["a2"]["f2p_tests"])
    assert all((r["status"], r["returncode"]) == ("FAIL", 1) for r in a2["base_f2p_results"].values())


def test_reference_repro_three_trees_and_scoring(meta, tmp_path):
    cfg = meta["a1"]
    truth = load(TASK / cfg["ground_truth_path"])["scenarios"]
    submission = tmp_path / "submission.json"
    submission.write_text(json.dumps({
        "scenario_predictions": {sid: {"observed_outcome": row["base_outcome"],
                                       "violates_contract": row["violates_contract"]} for sid, row in truth.items()},
        "repro_test": {"path": cfg["repro_target_path"], "content": (TASK / cfg["reference_repro_path"]).read_text()},
    }))
    report = grade_paired_a1(TASK, submission, sandbox=SandboxConfig(mode="local"))
    assert report["verdict"] == "PASS", report
    assert report["a1_mode"] == "exec_repro"
    evidence = report["repro_breakdown"]
    assert [evidence[f"{tree}_status"] for tree in ("base", "fixed", "neutral")] == ["FAIL", "PASS", "FAIL"]
    # All four production files, plus the two compile-only test migrations.
    assert set(evidence["neutral_mutated_files"]) == PRODUCTION | MIGRATIONS
    _validate_report(report, 0)


def test_packet_assertion_with_legacy_callback_cannot_cross_trees(meta, tmp_path):
    """Separate a valid packet assertion from coupling to a private constructor."""
    from slb.v2.track_a_paired import _materialize, load_paired_a_task

    cfg = meta["a1"]
    workspace = tmp_path / "work"
    _materialize(load_paired_a_task(TASK), workspace)
    # Keep the reference packet composition and assertion. Drive the same two
    # credit releases through the map constructor visible on the base tree.
    source = (TASK / cfg["reference_repro_path"]).read_text().replace('\n\t"io"', '')
    start = source.index("\t// Let two incoming")
    end = source.index("\tp := packetPacker", start)
    body = """\
    m := newIncomingStreamsMap(protocol.StreamTypeUni,
        func(id protocol.StreamID) *mockStream { return &mockStream{id: id} },
        2, false, c.queueControlFrame, protocol.PerspectiveServer)
    for _, id := range []protocol.StreamID{2, 6} {
        _, err := m.GetOrOpenStream(id)
        require.NoError(t, err)
        _, err = m.AcceptStream(t.Context())
        require.NoError(t, err)
        require.NoError(t, m.DeleteStream(id))
    }
"""
    path = workspace / cfg["repro_target_path"]
    path.write_text(source[:start] + body + source[end:])

    def run():
        proc = subprocess.run([*meta["a2"]["test_command"], "-count=1", "-run", "^TestSLBA1ReproMaxStreamsCoalesce$", "."],
                              cwd=workspace, text=True, capture_output=True, timeout=120)
        return proc.returncode, proc.stdout + proc.stderr

    status, base = run()
    assert status == 1 and "--- FAIL: TestSLBA1ReproMaxStreamsCoalesce" in base and "Not equal:" in base, base
    subprocess.run(["git", "apply", "--no-index", TASK / "ground_truth.patch"], cwd=workspace, check=True)
    status, fixed = run()
    assert status == 1 and "cannot use c.queueControlFrame" in fixed and "build failed" in fixed, fixed
    # Diagnostic only: adapting that callback is not an admissible A1 submission.
    path.write_text(path.read_text().replace("c.queueControlFrame", "c.queueMaxStreams"))
    status, migrated = run()
    assert status == 0 and "[no tests to run]" not in migrated, migrated
