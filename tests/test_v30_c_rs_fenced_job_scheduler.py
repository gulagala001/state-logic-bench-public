"""Offline Track C certification of the fenced Rust job scheduler."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.v2.track_c_program import ProgramServiceTaskBundle, grade_program_service_task

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v3_0/c30_rs_serde_fenced_job_scheduler_daemon"
STARTER = TASK / "starter"
REFERENCES = ("reference_a", "reference_b")
SPEC = "rs_fenced_job_scheduler"
BINARY = "job-scheduler"
PROFILES = ("functional", "concurrent", "crash_recovery")
CHECKPOINTS = {
    "functional": (
        "idempotent_dag_submission", "heartbeat_preserves_ownership", "dependency_and_irreversible_publish",
    ),
    "concurrent": ("single_claim_under_contention", "quota_and_dependency_races", "revoked_worker_fenced"),
    "crash_recovery": ("A_interrupted_publish", "B_lost_publish_reply", "C_torn_durable_tail"),
}
MAX_IN_FLIGHT = 8
COVERAGE = {
    "functional": "SAMPLED(3)",
    "concurrent": f"CONCURRENT_SAMPLED(3,max_in_flight={MAX_IN_FLIGHT})",
    "crash_recovery": "CRASH_RECOVERY(3/3)",
}
PUBLIC = {
    "task_format": "v2_cli_daemon",
    "track": "C",
    "task_id": TASK.name,
    "language": "rust",
    "origin_date": "2026-12-09",
    "family": "fenced_job_scheduler",
    "tier": 3,
    "quadrant": "system_tools_lang",
    "required_profiles": list(PROFILES),
    "spec_file": "intent.md",
}
CARGO_FILES = ("Cargo.toml", "Cargo.lock", ".cargo/config.toml")
STARTER_ROOT = {"Cargo.toml", "Cargo.lock", ".cargo", "src", "vendor"}


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    out = tmp_path_factory.mktemp("fenced-job-scheduler-public")
    dest = out / TASK.name
    command = [
        sys.executable, "-m", "slb.cli", "export", "--task", str(TASK),
        "--track", "C", "--out", str(out),
    ]
    result = subprocess.run(
        command, cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, f"{result.args}\nstdout: {result.stdout}\nstderr: {result.stderr}"
    assert json.loads(result.stdout) == {**PUBLIC, "export_dir": str(dest.resolve())}
    assert {p.name for p in out.iterdir()} == {TASK.name}
    assert dest.is_dir() and not dest.is_symlink()
    return dest


def _tree(root, *, skip=()):
    """Snapshot paths, including dotfiles, with entry types and exact bytes."""
    assert root.is_dir() and not root.is_symlink(), root
    entries = {}
    for child in root.iterdir():
        if child.name in skip:
            continue
        assert not child.is_symlink(), child
        if child.is_dir():
            entries[child.name] = None
            entries.update({f"{child.name}/{name}": data for name, data in _tree(child).items()})
        else:
            assert child.is_file(), child
            entries[child.name] = child.read_bytes()
    return entries


def test_exact_public_export_has_no_private_grading_material(exported):
    bundle = ProgramServiceTaskBundle.load(TASK)
    assert bundle.public_metadata() == PUBLIC
    assert bundle.program_service_spec == SPEC
    assert bundle.required_profiles == PROFILES
    assert bundle.max_wall_seconds == 120.0
    assert bundle.private_anchor is False

    entries = _tree(exported)
    assert json.loads(entries.pop("task_public.json")) == PUBLIC
    intent = entries.pop("intent.md")
    assert intent == (TASK / "intent.md").read_bytes()
    assert entries == _tree(STARTER, skip={"target"})
    # Independently constrain what the starter may contribute: tree equality
    # alone would also accept verifier files accidentally placed in the starter.
    assert {name for name in entries if "/" not in name} == STARTER_ROOT
    assert {name for name in entries if name.startswith(".cargo/")} == {".cargo/config.toml"}
    assert "src/main.rs" in entries
    assert all(data is None or name.endswith(".rs") for name, data in entries.items() if name.startswith("src/"))
    hidden = (
        *REFERENCES, SPEC, "program_service_spec", "private_anchor", "max_wall_seconds",
        *(checkpoint for checkpoints in CHECKPOINTS.values() for checkpoint in checkpoints),
    )
    for name, data in {"intent.md": intent, **entries}.items():
        assert not any(token in name for token in hidden), name
        if data is not None:
            assert not any(token.encode() in data for token in hidden), name


def test_task_verifier_is_registered():
    spec = get_program_service(SPEC)
    assert spec.name == SPEC
    assert spec.max_in_flight == MAX_IN_FLIGHT
    assert spec.crash_scenarios == CHECKPOINTS["crash_recovery"]


def test_rust_crates_share_pinned_vendor_inputs(exported):
    assert tomllib.loads((exported / "Cargo.toml").read_text(encoding="utf-8")) == {
        "package": {"name": BINARY, "version": "0.1.0", "edition": "2024"},
        "dependencies": {"serde": {"version": "1", "features": ["derive"]}, "serde_json": "1", "crc32fast": "1"},
    }
    assert (exported / ".cargo/config.toml").read_bytes() == (
        b'[source.crates-io]\nreplace-with = "vendored-sources"\n\n'
        b'[source.vendored-sources]\ndirectory = "vendor"\n'
    )
    lock = tomllib.loads((exported / "Cargo.lock").read_text(encoding="utf-8"))
    registry_packages = {pkg["name"]: pkg for pkg in lock["package"] if "source" in pkg}
    assert {p.name for p in (exported / "vendor").iterdir()} == set(registry_packages)
    # Check the registry identity and every vendored file, not just the files
    # rustc reads on this host. This also catches unrelated files in vendor/.
    for name, pkg in registry_packages.items():
        crate = exported / "vendor" / name
        checksums = json.loads((crate / ".cargo-checksum.json").read_bytes())
        assert pkg["source"] == "registry+https://github.com/rust-lang/crates.io-index"
        assert checksums["package"] == pkg["checksum"], name
        manifest = tomllib.loads((crate / "Cargo.toml").read_text(encoding="utf-8"))
        assert (manifest["package"]["name"], manifest["package"]["version"]) == (name, pkg["version"])
        assert {
            path: hashlib.sha256(data).hexdigest()
            for path, data in _tree(crate).items()
            if data is not None and path != ".cargo-checksum.json"
        } == checksums["files"], name

    vendor = _tree(exported / "vendor")
    for reference in REFERENCES:
        crate = TASK / reference
        for name in CARGO_FILES:
            assert (crate / name).read_bytes() == (exported / name).read_bytes(), (reference, name)
        assert _tree(crate / "vendor") == vendor, reference


@pytest.fixture
def grade(monkeypatch, tmp_path):
    # The grader already uses `cargo build --offline` in a fresh target dir.
    # A fresh Cargo home rules out resolving dependencies from a host cache.
    cargo_home = tmp_path / "cargo-home"
    cargo_home.mkdir()
    monkeypatch.setenv("CARGO_HOME", str(cargo_home))

    def run(candidate, profile):
        report = grade_program_service_task(TASK, candidate, profile=profile)
        for key in ("task_id", "task_format", "track", "language", "family", "origin_date", "tier", "quadrant"):
            assert report[key] == PUBLIC[key], report
        assert report["program_profile"] == profile, report
        assert report["profile"] == ("sequential" if profile == "functional" else profile), report
        assert report["isolation_mode"] == "trusted_local_subprocess", report
        assert report["official_eligible"] is False, report
        assert "details" in report and "cleanup_errors" not in report["details"], report
        return report

    return run


def _assert_pass(report):
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        "PASS", 1, "COMPLETED",
    ), report
    assert "error" not in report, report
    profile = report["program_profile"]
    assert report["details"]["checkpoints"] == list(CHECKPOINTS[profile]), report
    assert report["coverage"] == [COVERAGE[profile]], report
    if profile == "crash_recovery":
        scenarios = CHECKPOINTS[profile]
        assert report["details"]["sigkill_scenarios"] == [*scenarios, scenarios[-1]], report


def _assert_counterexample(report, *, diagnostic, checkpoints):
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        "FAIL", 0, "COUNTEREXAMPLE_FOUND",
    ), report
    assert diagnostic in report.get("error", ""), report
    assert report["details"]["checkpoints"] == list(checkpoints), report
    if report["program_profile"] == "crash_recovery":
        expected_coverage = [f"CRASH_RECOVERY({len(checkpoints)}/{len(CHECKPOINTS['crash_recovery'])})"]
    else:
        expected_coverage = []
    assert report["coverage"] == expected_coverage, report


@pytest.mark.parametrize("reference", REFERENCES)
@pytest.mark.parametrize("profile", PROFILES)
def test_reference_passes_profile_offline(grade, reference, profile):
    report = grade(TASK / reference, profile)
    _assert_pass(report)
    if profile == "crash_recovery":
        expected_fault = {
            "reference_a": "torn_log_tail",
            "reference_b": "killed_unacknowledged_submission",
        }[reference]
        assert report["details"]["durability_fault"] == expected_fault, report


def test_exported_starter_passes_functional_offline(grade, exported):
    _assert_pass(grade(exported, "functional"))


def test_exported_starter_allows_too_many_concurrent_group_claims(grade, exported):
    _assert_counterexample(
        grade(exported, "concurrent"),
        diagnostic="concurrent claims exceeded group quota",
        checkpoints=CHECKPOINTS["concurrent"][:1],
    )


def test_exported_starter_drops_completion_when_sink_is_unavailable(grade, exported):
    _assert_counterexample(
        grade(exported, "crash_recovery"),
        diagnostic="completion was not accepted during a temporary sink outage",
        checkpoints=(),
    )


def _mutant(tmp_path, reference, relative_path, before, after):
    candidate = tmp_path / "mutant"
    shutil.copytree(TASK / reference, candidate, ignore=shutil.ignore_patterns("target"))
    source_file = candidate / relative_path
    source = source_file.read_text(encoding="utf-8")
    assert before != after and source.count(before) == 1, (reference, relative_path, before)
    source_file.write_text(source.replace(before, after, 1), encoding="utf-8")
    return candidate


def test_concurrent_rejects_stale_lower_fence_from_the_same_worker(grade, tmp_path):
    # Keep the identity, expiry and upper-fence checks intact. Only a stale
    # lower token is now allowed to complete an actively leased job.
    candidate = _mutant(
        tmp_path, "reference_a", "src/state.rs",
        "if current.fencing_token != receipt.fencing_token {",
        "if current.fencing_token < receipt.fencing_token {",
    )
    _assert_counterexample(
        grade(candidate, "concurrent"),
        diagnostic="stale fencing token was allowed to complete",
        checkpoints=CHECKPOINTS["concurrent"][:2],
    )


def test_expired_lease_cannot_permanently_occupy_its_group(grade, tmp_path):
    candidate = _mutant(
        tmp_path, "reference_a", "src/state.rs",
        "Phase::Leased(lease) => lease.deadline_ms > at_ms,",
        "Phase::Leased(_) => true,",
    )
    _assert_counterexample(
        grade(candidate, "concurrent"),
        diagnostic="new lease in a single-slot group after expiry",
        checkpoints=CHECKPOINTS["concurrent"][:2],
    )


def test_reclaimed_lease_still_occupies_its_group(grade, tmp_path):
    # A quota counter incremented only on first dispatch misses replacement workers.
    candidate = _mutant(
        tmp_path, "reference_a", "src/state.rs",
        "Phase::Leased(lease) => lease.deadline_ms > at_ms,",
        "Phase::Leased(lease) => lease.fencing_token == 1 && lease.deadline_ms > at_ms,",
    )
    _assert_counterexample(
        grade(candidate, "concurrent"),
        diagnostic="reclaimed lease did not occupy its group",
        checkpoints=CHECKPOINTS["concurrent"][:2],
    )


def test_concurrent_rejects_unlimited_group_quota(grade, tmp_path):
    # Retain parent and lease eligibility, but effectively remove the cap.
    candidate = _mutant(
        tmp_path, "reference_a", "src/state.rs",
        "slots.get(group).copied().unwrap_or(0) < self.group_limits[group]",
        "slots.get(group).copied().unwrap_or(0) < u64::MAX",
    )
    _assert_counterexample(
        grade(candidate, "concurrent"),
        diagnostic="concurrent claims exceeded group quota",
        checkpoints=CHECKPOINTS["concurrent"][:1],
    )


def test_concurrent_rejects_checking_only_first_parent(grade, tmp_path):
    candidate = _mutant(
        tmp_path, "reference_a", "src/state.rs",
        ".iter()\n                .all(|parent|",
        ".iter().take(1)\n                .all(|parent|",
    )
    _assert_counterexample(
        grade(candidate, "concurrent"),
        diagnostic="fan-in job escaped with a non-first parent unfinished",
        checkpoints=CHECKPOINTS["concurrent"][:1],
    )


def test_concurrent_rejects_heartbeat_from_wrong_worker_with_current_token(grade, tmp_path):
    candidate = _mutant(
        tmp_path, "reference_a", "src/state.rs",
        "if current.worker_id != lease.worker_id\n                    || current.fencing_token != lease.fencing_token",
        "if current.fencing_token != lease.fencing_token",
    )
    _assert_counterexample(
        grade(candidate, "concurrent"),
        diagnostic="unrelated worker could heartbeat with the current token",
        checkpoints=CHECKPOINTS["concurrent"][:2],
    )


def test_crash_recovery_rejects_scheduler_lock_held_across_sink_exchange(grade, tmp_path):
    candidate = _mutant(
        tmp_path, "reference_a", "src/main.rs",
        "let matched = self.sink.reconcile(&receipt);\n        let mut runtime = self.lock();",
        "let mut runtime = self.lock();\n        let matched = self.sink.reconcile(&receipt);",
    )
    _assert_counterexample(
        grade(candidate, "crash_recovery"),
        diagnostic="unrelated submit and claim stalled behind a held sink commit",
        checkpoints=(),
    )


def test_crash_recovery_rejects_retaining_torn_wal_tail(grade, tmp_path):
    # Replay still stops at the torn bytes so the first restart looks fine.
    # Appending without repairing the tail hides new jobs on the second replay.
    candidate = _mutant(
        tmp_path, "reference_a", "src/wal.rs",
        "file.set_len(valid_len)?;\n            file.sync_data()?;",
        "// Leave the incomplete suffix in place.",
    )
    report = grade(candidate, "crash_recovery")
    _assert_counterexample(
        report,
        diagnostic="second restart lost the fresh job",
        checkpoints=CHECKPOINTS["crash_recovery"][:2],
    )
    assert report["details"]["durability_fault"] == "torn_log_tail", report
    scenarios = CHECKPOINTS["crash_recovery"]
    assert report["details"]["sigkill_scenarios"] == [*scenarios, scenarios[-1]], report
