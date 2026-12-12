"""Offline certification of the TypeScript form draft autosave broker."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, _validate_report, summarize_reports
from slb.v2.track_c_program import (
    ProgramServiceTaskBundle,
    export_program_service_task,
    grade_program_service_task,
)

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2/c22_ts_form_draft_autosave_broker"
STARTER = TASK / "starter"
REFERENCE = TASK / "reference"
STARTER_FILES = ("cli.ts", "draft.ts", "store.ts")
PROFILES = ("functional", "concurrent", "crash_recovery")
FUNCTIONAL_CHECKPOINTS = (
    "sequential_draft",
    "stale_version_preserves_latest",
    "save_receipts",
    "terminal_submission",
    "document_isolation",
)
CONCURRENT_CHECKPOINTS = ("competing_saves", "parallel_replays_and_documents", "submit_save_races")
CRASH_SCENARIOS = ("first_autosave", "overwrite_autosave", "submit_first_revision", "submit_after_edits")


@pytest.fixture(scope="module", autouse=True)
def node24():
    node = shutil.which("node")
    assert node is not None, "Node 24 must be available on PATH"
    result = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10, check=True)
    assert re.fullmatch(r"v24\.\d+\.\d+", result.stdout.strip()), result.stdout
    return node


def _slb(*args):
    # Use the console entry point from the same environment as pytest.
    entry = Path(sys.executable).with_name("slb")
    result = subprocess.run(
        [str(entry), *map(str, args)],
        capture_output=True, text=True,
        timeout=ProgramServiceTaskBundle.load(TASK).max_wall_seconds + 10,
    )
    assert result.returncode == 0, (result.args, result.stdout, result.stderr)
    return json.loads(result.stdout)


@pytest.fixture
def public_export(tmp_path):
    out = tmp_path / "public"
    metadata = _slb("export", "--task", TASK, "--out", out)
    exported = out / TASK.name
    assert metadata.pop("export_dir") == str(exported.resolve())
    assert list(out.iterdir()) == [exported]
    return exported, metadata


def test_public_export_exposes_only_intent_and_starter(tmp_path):
    exported = tmp_path / "export"
    metadata = export_program_service_task(TASK, exported)
    bundle = ProgramServiceTaskBundle.load(TASK)
    assert bundle.program_service_spec == bundle.family == "form_draft_autosave_broker"
    assert bundle.max_wall_seconds == 90.0 and bundle.private_anchor is False
    assert set(metadata) == {
        "task_id", "task_format", "track", "language", "origin_date", "family",
        "tier", "quadrant", "required_profiles", "spec_file",
    }
    assert metadata["task_id"] == TASK.name
    assert metadata["task_format"] == "v2_cli_daemon"
    assert metadata["track"] == "C"
    assert metadata["language"] == "typescript"
    assert metadata["origin_date"] == "2026-11-26"
    assert metadata["family"] == "form_draft_autosave_broker"
    assert metadata["tier"] == 3 and metadata["quadrant"] == "client_interaction"
    assert metadata["required_profiles"] == list(PROFILES)
    assert metadata["spec_file"] == "intent.md"

    exported_entries = {path.relative_to(exported).as_posix(): path for path in exported.rglob("*")}
    assert set(exported_entries) == {*STARTER_FILES, "intent.md", "task_public.json"}
    assert not exported.is_symlink()
    assert all(path.is_file() and not path.is_symlink() for path in exported_entries.values())
    for name in STARTER_FILES:
        assert exported_entries[name].read_bytes() == (STARTER / name).read_bytes()
    assert (exported / "intent.md").read_bytes() == (TASK / "intent.md").read_bytes()
    assert json.loads((exported / "task_public.json").read_bytes()) == metadata


@pytest.mark.parametrize("spoiler", [
    r"\b(?:locks?|locking|lockfiles?|mutex\w*|flock|semaphore|fsync|fdatasync|"
    r"rename(?:Sync|d|s)?|WAL|write[- ]ahead\s+log|journaling|schemas?|JSON)\b|锁|原子重命名",
    r"\b(?:threshold\w*|grader|verifier|max_in_flight|crash_recovery|wall_seconds|"
    r"SIGKILL|checkpoints?|interruptions|store\.ts|draft\.ts)\b|阈值|验证器",
    r"\b(?:" + "|".join(map(re.escape, FUNCTIONAL_CHECKPOINTS + CONCURRENT_CHECKPOINTS + CRASH_SCENARIOS)) + r")\b",
    r"\b\d+(?:\.\d+)?\s*(?:(?:µs|ms|s|seconds?|minutes?|kib|mib|gib|bytes?|percent)\b|%)",
    r"```|~~~|^\s*\|.*\|\s*$|^(?: {4}|\t)\S",
], ids=["implementation", "private-grader", "checkpoint-names", "numeric-threshold", "format"])
def test_intent_is_natural_language_without_implementation_or_grader_spoilers(spoiler):
    intent = (TASK / "intent.md").read_text(encoding="utf-8")
    assert 24 <= len(intent.splitlines()) <= 36
    assert not re.search(spoiler, intent, re.IGNORECASE | re.MULTILINE)


def test_exported_starter_can_save_and_reopen_a_draft(public_export, tmp_path, node24):
    exported, metadata = public_export
    assert metadata == ProgramServiceTaskBundle.load(TASK).public_metadata()
    store = tmp_path / "form drafts"
    document = ("--doc", "travel-form")
    tab = ("--tab", "tab-one")

    def call(command, *args):
        result = subprocess.run(
            [node24, "cli.ts", "--store", str(store), command, *args],
            cwd=exported, capture_output=True, text=True, encoding="utf-8", timeout=10,
        )
        assert result.returncode == 0, (result.args, result.stderr)
        return json.loads(result.stdout)

    call("init")
    opened = call("open", *document, *tab)
    assert {key: opened[key] for key in ("version", "status", "body")} == {
        "version": 0, "status": "draft", "body": "",
    }
    assert opened["token"]
    assert call("history", *document) == []
    body = "Zürich itinerary 🚆\r\nBring the reservation.\n"
    assert call(
        "autosave", *document, *tab, "--base-version", "0", "--save-id", "first-save", "--body", body,
    ) == {"version": 1, "status": "draft"}
    saved = {"version": 1, "status": "draft", "body": body}
    assert call("read", *document) == saved
    assert call("open", *document, *tab) == {**saved, "token": opened["token"]}
    assert call("history", *document) == [{"version": 1, "status": "draft"}]


def _assert_grade(report, profile, verdict):
    assert report["task_id"] == TASK.name and report["task_format"] == "v2_cli_daemon", report
    assert report["track"] == "C" and report["language"] == "typescript", report
    assert report["official_eligible"] is False, report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert report["program_profile"] == profile, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        ("PASS", "COMPLETED", 1) if verdict == "PASS" else ("FAIL", "COUNTEREXAMPLE_FOUND", 0)
    ), report
    if verdict == "FAIL":
        assert report["error"].strip(), report
    _validate_report(report, 1)


def _assert_interruptions(report, scenarios):
    interruptions = report["details"]["interruptions"]
    assert set(interruptions) == set(scenarios), report
    for evidence in interruptions.values():
        assert evidence["signal"] == "SIGKILL", report
        assert isinstance(evidence["event"], str) and evidence["event"].strip(), report
        assert isinstance(evidence["target"], str) and evidence["target"].strip(), report


def _reference_via_slb(profile, directory):
    saved = directory / f"{profile}.json"
    report = _slb(
        "grade", "--task", TASK, "--candidate", REFERENCE, "--profile", profile,
        "--out", saved, "--fail-on-non-pass",
    )
    assert json.loads(saved.read_bytes()) == report
    return report


@pytest.fixture(scope="module")
def starter_report():
    return grade_program_service_task(TASK, STARTER, profile="functional")


def test_reference_passes_all_profiles_and_scores_jointly(tmp_path, starter_report):
    functional = grade_program_service_task(TASK, REFERENCE, profile="functional")
    concurrent = _reference_via_slb("concurrent", tmp_path)
    crash = _reference_via_slb("crash_recovery", tmp_path)
    reports = [functional, concurrent, crash]
    for profile, report in zip(PROFILES, reports, strict=True):
        _assert_grade(report, profile, "PASS")
    assert functional["details"]["checkpoints"] == list(FUNCTIONAL_CHECKPOINTS), functional
    assert functional["coverage"] == [f"SAMPLED({len(FUNCTIONAL_CHECKPOINTS)})"], functional
    assert concurrent["details"]["checkpoints"] == list(CONCURRENT_CHECKPOINTS), concurrent
    token, = concurrent["coverage"]
    coverage = re.fullmatch(r"CONCURRENT_SAMPLED\((\d+),max_in_flight=(\d+)\)", token)
    assert coverage and int(coverage[1]) == len(CONCURRENT_CHECKPOINTS) and int(coverage[2]) == 6, concurrent
    assert crash["details"]["checkpoints"] == list(CRASH_SCENARIOS), crash
    count = len(CRASH_SCENARIOS)
    assert crash["coverage"] == [f"CRASH_RECOVERY({count}/{count})"], crash
    _assert_interruptions(crash, CRASH_SCENARIOS)

    joint = {"track_c_joint_profiles": DEFAULT_TRACK_C_JOINT_PROFILES}
    with pytest.raises(ValueError, match="missing required joint profile"):
        summarize_reports(reports[:-1], **joint)
    summary = summarize_reports(reports, **joint)["tracks"]["C"]
    assert summary["aggregation_mode"] == "joint_all_profiles"
    assert summary["required_profiles"] == list(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert summary["full_snapshot"]["task_count"] == 1
    assert summary["full_snapshot"]["micro_avg"] == summary["full_snapshot"]["family_macro_avg"] == 1.0
    assert set(summary["by_profile"]) == set(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert all(s["full_snapshot"]["micro_avg"] == 1.0 for s in summary["by_profile"].values())

    with pytest.raises(ValueError, match="submission_sha256"):
        summarize_reports([starter_report, concurrent, crash], **joint)
    starter = [starter_report, *(grade_program_service_task(TASK, STARTER, profile=p) for p in PROFILES[1:])]
    veto = summarize_reports(starter, **joint)["tracks"]["C"]
    assert veto["full_snapshot"]["task_count"] == 1
    assert veto["full_snapshot"]["micro_avg"] == 0.0
    assert veto["full_snapshot"]["verdict_counts"]["FAIL"] == 1


def _assert_stale_rejected(report):
    _assert_grade(report, "functional", "FAIL")
    assert report["details"]["checkpoints"] == list(FUNCTIONAL_CHECKPOINTS[:1]), report
    assert "stale autosave: expected version_conflict" in report["error"], report


def test_starter_fails_at_stale_autosave_after_happy_path(starter_report):
    _assert_stale_rejected(starter_report)


def _mutate(tmp_path, *changes):
    candidate = tmp_path / "mutant"
    shutil.copytree(REFERENCE, candidate)
    for relative, original, replacement in changes:
        path = candidate / relative
        source = path.read_text(encoding="utf-8")
        assert original != replacement and source.count(original) == 1, (relative, original)
        path.write_text(source.replace(original, replacement), encoding="utf-8")
    return candidate


def test_reject_autosave_ignoring_stale_base_version(tmp_path):
    candidate = _mutate(
        tmp_path,
        ("draft.ts", "  if (draft.version !== base) {", "  if (false && draft.version !== base) {"),
    )
    _assert_stale_rejected(grade_program_service_task(TASK, candidate, profile="functional"))


def test_reject_autosave_after_terminal_submit(tmp_path):
    candidate = _mutate(
        tmp_path,
        ("draft.ts", "  if (draft.status === 'submitted') throw new DraftError('submitted');\n", ""),
    )
    report = grade_program_service_task(TASK, candidate, profile="functional")
    _assert_grade(report, "functional", "FAIL")
    assert report["details"]["checkpoints"] == list(FUNCTIONAL_CHECKPOINTS[:3]), report
    assert "late autosave: expected submitted" in report["error"], report


def test_reject_interrupted_in_place_draft_overwrite(tmp_path):
    # Successful writes still publish the same data, but an interruption can destroy the old revision.
    candidate = _mutate(
        tmp_path,
        ("store.ts", "  const fd = openSync(temp, 'w', 0o600);", "  const fd = openSync(path, 'w', 0o600);"),
        ("store.ts", "    renameSync(temp, path);\n", ""),
    )
    report = grade_program_service_task(TASK, candidate, profile="crash_recovery")
    _assert_grade(report, "crash_recovery", "FAIL")
    assert report["details"]["checkpoints"] == [], report
    assert report["coverage"] == [f"CRASH_RECOVERY(0/{len(CRASH_SCENARIOS)})"], report
    _assert_interruptions(report, CRASH_SCENARIOS[:1])
    assert "read failed" in report["error"], report
    assert re.search(
        r"invalid[ _]state|corrupt|invalid[ _]json|malformed|unterminated|unexpected end|json at position|parse",
        report["error"], re.IGNORECASE,
    ), report
