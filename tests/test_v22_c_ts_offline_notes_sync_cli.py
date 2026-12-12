"""Offline certification of the TypeScript offline notes sync Track C task."""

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

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2/c22_ts_offline_notes_sync_cli"
STARTER = TASK / "starter"
REFERENCE = TASK / "reference"
PROFILES = ("functional", "concurrent", "crash_recovery")
PROFILE_SECONDS = 90
STARTER_FILES = {"cli.ts", "store.ts", "sync.ts"}
PUBLIC = {
    "task_format": "v2_cli_daemon",
    "track": "C",
    "task_id": TASK.name,
    "language": "typescript",
    "origin_date": "2026-11-26",
    "family": "offline_notes_sync_cli",
    "tier": 3,
    "quadrant": "client_interaction",
    "required_profiles": list(PROFILES),
    "spec_file": "intent.md",
}
FUNCTIONAL_CHECKPOINTS = (
    "updates_deletes_and_paths",
    "offline_edits_preserve_both",
    "replay_and_multi_peer",
    "concurrent_edit_and_delete",
)
CONCURRENT_CHECKPOINTS = (
    "mixed_process_wave_0",
    "mixed_process_wave_1",
    "mixed_process_wave_2",
    "no_lost_writes_and_convergence",
)
CRASH_CHECKPOINTS = (
    "write_new_note",
    "overwrite_existing_note",
    "sync_local_receiver",
    "sync_peer_receiver",
)


@pytest.fixture(scope="module", autouse=True)
def node24():
    node = shutil.which("node")
    assert node is not None, "Node 24 must be available on PATH"
    result = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert re.fullmatch(r"v24\.\d+\.\d+", result.stdout.strip()), result.stdout
    return node


def _slb(*args):
    # Resolve the installed console entry point in pytest's own environment.
    script = Path(sys.executable).with_name("slb")
    result = subprocess.run(
        [str(script), *map(str, args)], capture_output=True, text=True,
        timeout=PROFILE_SECONDS + 5,  # Process startup and report serialization.
    )
    assert result.returncode == 0, (result.args, result.stdout, result.stderr)
    return json.loads(result.stdout)


def _assert_exact_export(exported, metadata):
    assert metadata == PUBLIC
    assert exported.is_dir() and not exported.is_symlink()
    entries = {p.relative_to(exported).as_posix(): p for p in exported.rglob("*")}
    assert set(entries) == {*STARTER_FILES, "intent.md", "task_public.json"}
    assert all(p.is_file() and not p.is_symlink() for p in entries.values())
    for name in STARTER_FILES:
        assert entries[name].read_bytes() == (STARTER / name).read_bytes()
    assert entries["intent.md"].read_bytes() == (TASK / "intent.md").read_bytes()
    assert json.loads(entries["task_public.json"].read_bytes()) == PUBLIC


def test_exact_public_export(tmp_path):
    out = tmp_path / "export"
    _assert_exact_export(out, export_program_service_task(TASK, out))
    assert ProgramServiceTaskBundle.load(TASK).max_wall_seconds == PROFILE_SECONDS


@pytest.fixture
def public_export(tmp_path):
    out = tmp_path / "public"
    metadata = _slb("export", "--task", TASK, "--out", out)
    exported = out / TASK.name
    assert metadata.pop("export_dir") == str(exported.resolve())
    assert list(out.iterdir()) == [exported]
    _assert_exact_export(exported, metadata)
    return exported


@pytest.mark.parametrize("spoiler", [
    r"\b(?:lock(?:s|ed|ing|files?)?|mutex\w*|flock|semaphore|fsync|fdatasync|"
    r"atomic\s+rename|renameSync|WAL|write[- ]ahead\s+log|journal\w*|"
    r"vector[ -]+clocks?|Lamport|CRDTs?)\b|锁|原子重命名",
    r"\b(?:threshold\w*|grader|verifier|max_in_flight|crash_recovery|wall_seconds|"
    r"SIGKILL|checkpoints?|interruptions|JSON|schemas?|tombstones?)\b|阈值|验证器",
    r"\b(?:" + "|".join(map(re.escape, FUNCTIONAL_CHECKPOINTS + CONCURRENT_CHECKPOINTS + CRASH_CHECKPOINTS)) + r")\b",
    r"\b\d+(?:\.\d+)?\s*(?:(?:µs|ms|s|seconds?|minutes?|kib|mib|gib|bytes?|percent)\b|%)",
    r"```|~~~|^\s*\|.*\|\s*$|^(?: {4}|\t)\S",
], ids=["implementation", "private-grader", "checkpoint-names", "numeric-threshold", "format"])
def test_intent_leaves_design_to_contestant(spoiler):
    intent = (TASK / "intent.md").read_text(encoding="utf-8")
    assert 24 <= len(intent.splitlines()) <= 36
    assert not re.search(spoiler, intent, re.MULTILINE | re.IGNORECASE)


def test_exported_starter_has_a_happy_path(public_export, tmp_path, node24):
    def note_cmd(vault, command, *args, ok=True):
        result = subprocess.run(
            [node24, "cli.ts", "--vault", str(vault), command, *map(str, args)],
            cwd=public_export, capture_output=True, timeout=10,
        )
        if ok:
            assert result.returncode == 0, (result.args, result.stderr)
        else:
            assert result.returncode != 0 and result.stderr.strip(), result
        return result.stdout

    local, peer = tmp_path / "local vault", tmp_path / "peer vault"
    for vault in local, peer:
        note_cmd(vault, "init")
        assert note_cmd(vault, "list") == b""

    primary, secondary = "work/meeting notes.md", "personal/über.md"
    text = "Préparation\r\n- Bring notes\n\n"
    file_content = "A café 🍵\r\nNo trailing newline".encode()
    input_file = tmp_path / "import.txt"
    input_file.write_bytes(file_content)
    note_cmd(local, "write", "--note", primary, "--content", text)
    note_cmd(peer, "write", "--note", secondary, "--file", input_file)
    note_cmd(local, "write", "--note", primary, ok=False)
    note_cmd(local, "write", "--note", primary, "--content", text, "--file", input_file, ok=False)
    assert note_cmd(local, "read", "--note", primary) == text.encode()

    note_cmd(local, "sync", "--peer", peer)
    for vault in local, peer:
        assert sorted(note_cmd(vault, "list").decode().splitlines()) == sorted([primary, secondary])
        assert note_cmd(vault, "read", "--note", primary) == text.encode()
        assert note_cmd(vault, "read", "--note", secondary) == file_content

    note_cmd(local, "delete", "--note", primary)
    note_cmd(peer, "sync", "--peer", local)
    for vault in local, peer:
        assert note_cmd(vault, "list").decode().splitlines() == [secondary]
        note_cmd(vault, "read", "--note", primary, ok=False)
        assert note_cmd(vault, "read", "--note", secondary) == file_content


def _assert_report(report, profile, verdict):
    for key in ("task_id", "track", "task_format", "language", "origin_date", "family", "tier", "quadrant"):
        assert report[key] == PUBLIC[key], report
    assert report["official_eligible"] is False, report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert report["program_profile"] == profile, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        ("PASS", "COMPLETED", 1) if verdict == "PASS" else ("FAIL", "COUNTEREXAMPLE_FOUND", 0)
    ), report
    assert 0 <= report["wall_seconds"] <= PROFILE_SECONDS, report
    if verdict == "PASS":
        assert "error" not in report, report
    else:
        assert report["error"].strip(), report
        if profile != "crash_recovery":
            assert report["coverage"] == [], report
    _validate_report(report, 1)


def _grade(candidate, profile):
    return grade_program_service_task(TASK, candidate, profile=profile, max_wall_seconds=PROFILE_SECONDS)


def _mutate(tmp_path, *changes):
    project = tmp_path / "mutant"
    shutil.copytree(REFERENCE, project)
    for relative, old, new in changes:
        path = project / relative
        source = path.read_text(encoding="utf-8")
        assert old != new and source.count(old) == 1, (relative, old)
        path.write_text(source.replace(old, new), encoding="utf-8")
    return project


def _reference_via_slb(profile, tmp_path):
    saved = tmp_path / "reports" / f"{profile}.json"
    report = _slb(
        "grade", "--task", TASK, "--candidate", REFERENCE, "--profile", profile,
        "--out", saved, "--fail-on-non-pass",
    )
    assert json.loads(saved.read_bytes()) == report
    return report


def test_reference_passes_all_profiles_and_scores_jointly(tmp_path):
    reports = [
        _grade(REFERENCE, "functional"),
        _reference_via_slb("concurrent", tmp_path),
        _reference_via_slb("crash_recovery", tmp_path),
    ]
    for profile, report in zip(PROFILES, reports, strict=True):
        _assert_report(report, profile, "PASS")
    functional, concurrent, crash = reports
    assert functional["coverage"] == ["SAMPLED(4)"], functional
    assert functional["details"]["checkpoints"] == list(FUNCTIONAL_CHECKPOINTS), functional
    assert concurrent["coverage"] == ["CONCURRENT_SAMPLED(4,max_in_flight=6)"], concurrent
    assert concurrent["details"]["checkpoints"] == list(CONCURRENT_CHECKPOINTS), concurrent
    assert crash["coverage"] == ["CRASH_RECOVERY(4/4)"], crash
    assert crash["details"]["checkpoints"] == list(CRASH_CHECKPOINTS), crash
    _assert_interruptions(crash, CRASH_CHECKPOINTS)

    joint = {"track_c_joint_profiles": DEFAULT_TRACK_C_JOINT_PROFILES}
    with pytest.raises(ValueError, match="missing"):
        summarize_reports(reports[:-1], **joint)
    summary = summarize_reports(reports, **joint)["tracks"]["C"]
    assert summary["aggregation_mode"] == "joint_all_profiles"
    assert summary["required_profiles"] == list(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert summary["full_snapshot"]["task_count"] == 1
    assert summary["full_snapshot"]["family_macro_avg"] == 1.0
    assert summary["full_snapshot"]["micro_avg"] == 1.0
    assert set(summary["by_profile"]) == set(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert all(p["full_snapshot"]["micro_avg"] == 1.0 for p in summary["by_profile"].values())


def _assert_interruptions(report, scenarios):
    interruptions = report["details"]["interruptions"]
    assert set(interruptions) == set(scenarios), report
    for scenario in scenarios:
        evidence = interruptions[scenario]
        assert isinstance(evidence, dict), report
        assert evidence["signal"] == "SIGKILL", report
        assert evidence["event"] in {
            "existing data file shrank during command",
            "existing data file modified during command",
            "new data written during command",
        }, report
        side = "peer" if scenario == "sync_peer_receiver" else "local"
        assert evidence["target"] == f"{scenario}-{side}", report


_LOST_WRITE = "lost a successful concurrent write"
_NO_CONFLICT_COPY = "concurrent edits must keep exactly one conflict copy, found 0"


def _assert_concurrent_rejection(report, *, unlocked=False):
    # Scheduling can either expose a racing CLI failure during a wave or
    # leave all commands looking successful until we check the merged data.
    checkpoints = report["details"]["checkpoints"]
    assert checkpoints == list(CONCURRENT_CHECKPOINTS[:len(checkpoints)]), report
    assert len(checkpoints) < len(CONCURRENT_CHECKPOINTS), report
    error = report["error"]
    if error == _LOST_WRITE or _NO_CONFLICT_COPY in error:
        assert checkpoints == list(CONCURRENT_CHECKPOINTS[:3]), report
        assert not unlocked or error == _LOST_WRITE, report
    elif error == "read during parallel write/sync returned damaged content":
        assert len(checkpoints) < 3, report
    else:
        expected = (
            r"EEXIST|ENOENT|invalid contents of blob "
            if unlocked else r"JSON|Unexpected end of|Unterminated string"
        )
        assert "failed (exit 1)" in error and re.search(expected, error), report


@pytest.mark.parametrize("profile", PROFILES)
def test_starter_is_rejected(profile):
    report = _grade(STARTER, profile)
    _assert_report(report, profile, "FAIL")
    checkpoints = report["details"]["checkpoints"]
    if profile == "functional":
        assert checkpoints == ["updates_deletes_and_paths"], report
        assert _NO_CONFLICT_COPY in report["error"], report
    elif profile == "concurrent":
        _assert_concurrent_rejection(report)
    else:
        assert checkpoints == [], report
        assert report["coverage"] == ["CRASH_RECOVERY(0/4)"], report
        _assert_interruptions(report, ("write_new_note",))
        assert "write_new_note-local: 'list' failed (exit 1)" in report["error"], report
        assert re.search(r"JSON|Unexpected end of|Unterminated string", report["error"]), report


def test_reject_uncoordinated_vault_processes(tmp_path):
    # Bypass exclusion, but keep the same commit and synchronization logic.
    mutant = _mutate(tmp_path, ("lock.ts", "  return acquire(0);", "  return run(dirs);"))
    report = _grade(mutant, "concurrent")
    _assert_report(report, "concurrent", "FAIL")
    _assert_concurrent_rejection(report, unlocked=True)


def test_reject_timestamp_only_conflict_resolution(tmp_path):
    # Keep causal removal intact to isolate the regression: when two edits
    # survive the join, choose only the one with the newest wall-clock time.
    mutant = _mutate(
        tmp_path,
        ("store.ts", "device: string; seq: number; blob: string };",
         "device: string; seq: number; blob: string; updatedAt: number };"),
        ("store.ts", "{ device: vault.device, seq, blob }", "{ device: vault.device, seq, blob, updatedAt: Date.now() }"),
        ("sync.ts", "  ].sort(compareDrafts);",
         "  ].sort((a, b) => b.updatedAt - a.updatedAt || compareDrafts(a, b)).slice(0, 1);"),
    )
    report = _grade(mutant, "functional")
    _assert_report(report, "functional", "FAIL")
    assert report["details"]["checkpoints"] == ["updates_deletes_and_paths"], report
    assert _NO_CONFLICT_COPY in report["error"], report


def test_reject_conflict_proliferation_on_replay(tmp_path):
    # Preserve the first conflict. On replay, mistakenly persist another
    # copy of a draft that both replicas already know about.
    mutant = _mutate(
        tmp_path,
        ("sync.ts", "  compareDrafts, draftId, liveBlobs, loadVault, publishVault,",
         "  compareDrafts, draftId, liveBlobs, loadVault, mutateNote, publishVault,"),
        ("sync.ts", "    const merged = mergeVaults(local, peer);", """    const merged = mergeVaults(local, peer);
    for (const [key, drafts] of [...merged.notes]) {
      if ((local.notes.get(key)?.length ?? 0) < 2 || (peer.notes.get(key)?.length ?? 0) < 2) continue;
      if (drafts.length < 2) continue;
      let n = 1;
      while (merged.notes.has(`${key}.extra-conflict-${n}`)) n++;
      mutateNote(merged, `${key}.extra-conflict-${n}`, drafts[1].blob);
    }"""),
    )
    report = _grade(mutant, "functional")
    _assert_report(report, "functional", "FAIL")
    assert report["details"]["checkpoints"] == list(FUNCTIONAL_CHECKPOINTS[:2]), report
    assert "note paths differ (missing [], unexpected" in report["error"], report
    assert ".extra-conflict-" in report["error"], report


def test_reject_in_place_note_overwrite_interrupted_by_sigkill(tmp_path):
    # Reuse the old note's data file as scratch during an overwrite. A
    # completed overwrite still publishes the new hash, but a killed process
    # leaves the old manifest pointing at the unfinished replacement.
    mutant = _mutate(
        tmp_path,
        ("cli.ts", "        const blob = file === undefined ? importText(vaultDir, content!) : importFile(vaultDir, file);",
         "        const old = vault.notes.get(path)?.[0]?.blob;\n"
         "        const blob = file === undefined ? importText(vaultDir, content!) : importFile(vaultDir, file, old);"),
        ("store.ts", "function stageBlob(dir: string, chunks: Iterable<Buffer>, expected?: string): string {",
         "function stageBlob(dir: string, chunks: Iterable<Buffer>, expected?: string, old?: string): string {"),
        ("store.ts", "  const stage = nextBlob(dir);\n  const fd = openSync(stage, 'wx', 0o600);",
         "  const stage = old === undefined ? nextBlob(dir) : blobPath(dir, old);\n"
         "  const fd = openSync(stage, old === undefined ? 'wx' : 'w', 0o600);"),
        ("store.ts", "    rmSync(stage, { force: true });\n  }\n}",
         "    if (old === undefined) rmSync(stage, { force: true });\n  }\n}"),
        ("store.ts", "export function importFile(dir: string, path: string): string {\n"
         "  return stageBlob(dir, fileChunks(path));",
         "export function importFile(dir: string, path: string, old?: string): string {\n"
         "  return stageBlob(dir, fileChunks(path), undefined, old);"),
    )
    report = _grade(mutant, "crash_recovery")
    _assert_report(report, "crash_recovery", "FAIL")
    assert report["coverage"] == ["CRASH_RECOVERY(1/4)"], report
    assert report["details"]["checkpoints"] == ["write_new_note"], report
    _assert_interruptions(report, CRASH_CHECKPOINTS[:2])
    assert report["error"] == "interrupted write exposed an incomplete note", report
