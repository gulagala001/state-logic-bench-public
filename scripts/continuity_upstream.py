"""Non-scoring transfer check on unchanged LiteQueue tests, for release 2 only.

Obtain the repository from https://github.com/litements/litequeue. We run
only the common portion of the two products' requirements. No upstream
answer, test or checkout is made available during generation.
"""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from slb.continuity.runner import save, snapshot
from slb.continuity.transport import image_id
from slb.track_a.a2_grader import _verify_junit_xml

COMMIT = "44225b1143da12038243a0628c15f5c813481e34"
SUITES = {
    "test_idempotency.py": (
        "put_replay_returns_the_original_message",
        "put_replay_returns_the_current_message_state",
        "put_without_a_key_always_creates_a_new_message",
        "different_keys_can_use_the_same_data",
        "idempotency_keys_are_case_sensitive",
        "idempotency_key_does_not_control_fifo_order",
        "prune_releases_a_completed_idempotency_key",
        "prune_can_keep_a_failed_key_reserved",
        "idempotent_put_uses_the_callers_transaction",
        "immediate_transactions_serialize_concurrent_keyed_puts",
        "replay_survives_close_and_reopen",
        "same_key_is_independent_in_each_queue_file",
        "concurrent_replays_create_one_message",
        "concurrent_conflicting_replays_choose_one_payload",
    ),
    "test_message_claim_ids.py": (
        "claim_owned_transitions_reject_invalid_source_states",
    ),
}
SELECTORS = [f"{file}::test_{test}" for file, tests in SUITES.items() for test in tests]


def run(repo, out, entries, image):
    ident = image_id(image)
    out.mkdir(parents=True, exist_ok=False, mode=0o700)
    tests = out / "upstream-tests"
    tests.mkdir()
    baseline = out / "original/litequeue"
    baseline.mkdir(parents=True)

    def source(relative):
        return subprocess.check_output(["git", "--no-replace-objects", "show", COMMIT + ":" + relative], cwd=repo)

    for file in ("__init__.py", "migrations.py"):
        (baseline / file).write_bytes(source("src/litequeue/" + file))
    for file in SUITES:
        (tests / file).write_bytes(source("tests/" + file))
    (out / "LICENSE").write_bytes(source("LICENSE"))
    result = {"purpose": "independent common-contract check, not scored", "upstream": COMMIT,
              "image": ident, "selectors": SELECTORS, "runs": {}}
    for alias, entry in [("upstream", baseline.parent), *entries]:
        if not alias.isalnum() or alias in result["runs"]:
            raise ValueError("invalid participant label")
        workspace = out / alias
        workspace.mkdir()
        src = workspace / "src"
        digest = snapshot(entry.resolve(), src)
        junit = workspace / "junit"
        junit.mkdir()
        junit.chmod(0o777)
        cmd = [
            "docker", "run", "--rm", "--pull", "never", "--network", "none", "--read-only",
            "--user", "65534:65534", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", "512m", "--cpus", "2", "--pids-limit", "64",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=96m", "-w", "/tests",
            "-v", f"{tests}:/tests:ro", "-v", f"{src}:/code:ro", "-v", f"{junit}:/out:rw",
            "-e", "PYTHONPATH=/code", "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1", ident,
            "python3", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "junit_family=xunit1",
            "--junitxml=/out/result.xml", *SELECTORS,
        ]
        with (workspace / "pytest.log").open("xb") as log:
            code = subprocess.run(cmd, timeout=100, stdout=log, stderr=subprocess.STDOUT).returncode
        outcomes = {}
        verdict, count, failed, detail = _verify_junit_xml(
            junit / "result.xml", SELECTORS, workspace=Path("/tests"), selector_outcomes=outcomes,
        )
        if (code, verdict) not in ((0, "VERIFIED_PASS"), (1, "VERIFIED_FAIL")) or count != len(SELECTORS):
            raise RuntimeError(f"{alias}: incomplete upstream observation: {detail}")
        result["runs"][alias] = {"src": digest, "ran": count, "failures": failed, "outcomes": outcomes}
        print(alias, count, "exercised;", failed, "failed", flush=True)
    save(out / "common.json", result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--run", action="append", default=[], help="NAME=episode_archive (release 2 only)")
    parser.add_argument("--docker-image", default="slb-multilang:2027")
    args = parser.parse_args()
    entries = [(name, Path(folder) / "releases/2/src") for name, folder in (s.split("=", 1) for s in args.run)]
    run(args.repo, args.out.resolve(), entries, args.docker_image)
