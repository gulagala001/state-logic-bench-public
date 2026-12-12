"""Provenance, export isolation, and certification for the paired NATS task."""

from __future__ import annotations

import hashlib
import json
import re
import stat
import subprocess
from pathlib import Path

import pytest

TASK_ID = "a23_oss_nats_deferred_pull_statuses"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_3" / TASK_ID
UPSTREAM_BASE = "c09451583a3c029581e07c261aec87f08070b016"
FIXED_BLOBS = {
    "server/consumer.go": "3061cf9ad7b27a2eae23a4c1a3be93bc7c0077c5",
    "server/jetstream_cluster.go": "cd6edfb66245911e977486019460faef3a24e34c",
}
HIDDEN_TEST = "server/slbprobe/slb_deferred_pull_statuses_test.go"


def cli(*args: str, expected_exit: int = 0) -> dict:
    result = subprocess.run(
        ["slb", *args, "--task", str(TASK)], capture_output=True, text=True, timeout=360,
    )
    assert result.returncode == expected_exit, result.stdout + result.stderr
    return json.loads(result.stdout)


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", f"--git-dir={TASK / 'repo_bare'}", *args], timeout=20)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def blob_oid(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()


@pytest.fixture(scope="module")
def metadata():
    return read_json(TASK / "task.json")


@pytest.fixture(scope="module")
def frozen_tree(metadata):
    entries = {}
    for record in git("ls-tree", "-rz", metadata["base_commit"]).split(b"\0"):
        if record:
            info, name = record.split(b"\t", 1)
            mode, kind, oid = info.decode("ascii").split()
            assert kind == "blob" and mode in {"100644", "100755"}, record
            entries[name.decode("utf-8")] = (mode, oid)
    return entries


def test_authentic_vendored_single_commit(metadata, frozen_tree, tmp_path):
    base = metadata["base_commit"]
    assert (metadata["language"], metadata["quadrant"], metadata["origin_date"]) == (
        "go", "distributed_physical_control", "2026-11-24",
    )
    provenance = metadata["provenance"]
    assert (provenance["upstream_repo"], provenance["upstream_pr"], provenance["base_commit"]) == (
        "nats-io/nats-server", 8935, UPSTREAM_BASE,
    )
    assert provenance["license"] == "Apache-2.0"
    assert frozen_tree[provenance["license_path"]][1] == "261eeb9e9f8b2b4b0d119366dda99c6fd7d35c64"
    assert frozen_tree["go.sum"][1] == "e8f7ad13b66ff7ea2afe0b8201772d1254d46535"
    assert git("show-ref").decode().splitlines() == [f"{base} refs/heads/base"]
    assert (TASK / "repo_bare/refs/heads/base").read_text().strip() == base
    assert git("symbolic-ref", "HEAD").strip() == b"refs/heads/base"
    assert git("rev-list", "--all", "--count").strip() == b"1"
    assert HIDDEN_TEST not in frozen_tree
    assert "vendor/modules.txt" in frozen_tree
    assert "-mod=vendor" in metadata["a2"]["test_command"]
    assert len(metadata["a2"]["f2p_tests"]) == len(metadata["a2"]["p2p_tests"]) == 3

    patch = TASK / "ground_truth.patch"
    assert re.findall(r"^diff --git a/(\S+) b/\1$", patch.read_text(), re.MULTILINE) == list(FIXED_BLOBS)
    for relpath in FIXED_BLOBS:
        target = tmp_path / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git("show", f"{base}:{relpath}"))
    subprocess.run(["git", "apply", str(patch)], cwd=tmp_path, check=True, timeout=10)
    for relpath, expected in FIXED_BLOBS.items():
        assert blob_oid((tmp_path / relpath).read_bytes()) == expected


@pytest.mark.parametrize("part", ["A1", "A2"])
def test_cli_export_only_public_assets_and_frozen_tree(part, metadata, frozen_tree, tmp_path):
    root = tmp_path / part
    exported = cli("export", "--track", part, "--out", str(root))
    out = root / TASK_ID
    assert Path(exported["export_dir"]) == out
    prompt = f"{part.lower()}_prompt.md"
    public = {prompt, "task_public.json"}
    if part == "A1":
        public |= {"a1_scenarios.json", "a1_schema.json"}
    assert {path.name for path in out.iterdir()} == public | {"workspace"}
    assert read_json(out / "task_public.json") == {
        "part": part, "track": part,
        **{k: metadata[k] for k in (
            "task_format", "task_id", "base_commit", "origin_date", "family", "tier", "quadrant", "language",
        )},
    }
    provenance = metadata["provenance"]
    secret = {
        provenance["upstream_url"], UPSTREAM_BASE, provenance["pr_head_commit"], provenance["merge_commit"],
        "#8935", HIDDEN_TEST, "repo_bare", "a1_ground_truth.json", "a1_runner.py", "ground_truth.patch",
        "test.patch", "f2p_tests", "p2p_tests", "base_outcome", "fixed_outcome", "required_transitions",
        "forbidden_transitions",
    }
    for name in public:
        text = (out / name).read_text(encoding="utf-8")
        assert not any(word.casefold() in text.casefold() for word in secret), name
        if name != "task_public.json":
            assert (out / name).read_bytes() == (TASK / name).read_bytes()
    if part == "A2":
        text = (out / prompt).read_text(encoding="utf-8")
        assert all(token in text for token in ("JetStream", "reply subject", "404", "408", "409"))
        assert not re.search(
            r"\.go\b|waitingDeliver(y|ies)|pendingDeliveries|sendPullStatus|applyConsumerMsgOpLocked"
            r"|\b(slot|map|queue|slice|append|overwrite|fifo)\b", text, re.IGNORECASE,
        )
    tree = {}
    workspace = out / "workspace"
    for entry in workspace.rglob("*"):
        assert not entry.is_symlink()
        if not entry.is_dir():
            mode = entry.stat().st_mode
            assert stat.S_ISREG(mode), entry
            tree[entry.relative_to(workspace).as_posix()] = (
                "100755" if mode & stat.S_IXUSR else "100644", blob_oid(entry.read_bytes()),
            )
    assert tree == frozen_tree


def test_cli_verify_ground_truth(metadata):
    cert = cli("verify-a-gt")
    assert cert["verified"] and cert["a1_certified"] and cert["a2_certified"], cert
    assert (cert["task_id"], cert["base_commit"]) == (TASK_ID, metadata["base_commit"])
    a1 = cert["a1"]
    scenarios = read_json(TASK / "a1_ground_truth.json")["scenarios"]
    assert (a1["violations"], a1["non_violations"]) == (3, 3)
    assert (a1["reference_verdict"], a1["optimistic_verdict"]) == ("PASS", "FAIL")
    for version in ("base", "fixed"):
        assert a1[f"{version}_outcomes"] == {sid: row[f"{version}_outcome"] for sid, row in scenarios.items()}
    a2 = cert["a2"]
    assert all(a2[key] is True for key in ("base_f2p_failed", "base_p2p_passed", "gt_f2p_passed", "gt_p2p_passed"))
    assert a2["fixed_verdict"] == "PASS"
    assert set(a2["base_f2p_results"]) == set(metadata["a2"]["f2p_tests"])
    for selector, result in a2["base_f2p_results"].items():
        assert (result["status"], result["returncode"]) == ("FAIL", 1), result
        assert selector.split("::")[1] in result["detail"], result


def test_cli_rejects_diagnosis_without_state_machine(tmp_path):
    truth = read_json(TASK / "a1_ground_truth.json")
    submission = tmp_path / "a1_submission.json"
    submission.write_text(json.dumps({
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        **{key: [values[0] for values in truth[key].values()] for key in ("state_carriers", "affected_entrypoints")},
    }), encoding="utf-8")
    report = cli("grade", "--track", "A1", "--candidate", str(submission), "--fail-on-non-pass", expected_exit=1)
    assert report["verdict"] == "INVALID", report
    assert "reconstructed_state_machine" in report["error_message"], report


def test_cli_rejects_empty_patch(tmp_path):
    patch = tmp_path / "empty.patch"
    patch.touch()
    report = cli("grade", "--track", "A2", "--candidate", str(patch), "--fail-on-non-pass", expected_exit=1)
    assert (report["verdict"], report["error_kind"]) == ("FAIL", "EMPTY_CANDIDATE_PATCH"), report
