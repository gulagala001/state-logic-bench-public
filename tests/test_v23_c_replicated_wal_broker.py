"""Offline certification for the segmented WAL and its external replica boundary."""

import json
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, summarize_reports
from slb.v2.track_c_program import ProgramServiceContext, ProgramServiceTaskBundle, grade_program_service_task

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/c23_rs_replicated_wal_broker_cli"
REFERENCE = TASK / "reference"
STARTER = TASK / "starter"
SPEC = "rs_replicated_wal_broker"
PROFILES = ("functional", "concurrent", "crash_recovery")
PUBLIC = {
    "task_format": "v2_cli_daemon",
    "track": "C",
    "task_id": TASK.name,
    "language": "rust",
    "origin_date": "2026-11-27",
    "family": "replicated_wal_broker",
    "tier": 3,
    "quadrant": "system_tools_lang",
    "required_profiles": list(PROFILES),
    "spec_file": "intent.md",
}
STARTER_FILES = {"Cargo.toml", "README.md", "src/main.rs", "src/replica.rs", "src/spool.rs"}


def _slb(*args):
    result = subprocess.run(
        [str(Path(sys.executable).with_name("slb")), *map(str, args)],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, (result.args, result.stdout, result.stderr)
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    out = tmp_path_factory.mktemp("wal-public")
    dest = out / TASK.name
    assert _slb("export", "--task", TASK, "--track", "C", "--out", out) == {
        **PUBLIC, "export_dir": str(dest.resolve()),
    }
    return dest


def test_export_contains_only_the_intent_and_public_prototype(exported):
    bundle = ProgramServiceTaskBundle.load(TASK)
    assert bundle.public_metadata() == PUBLIC
    assert bundle.program_service_spec == SPEC and bundle.private_anchor is False
    assert get_program_service(SPEC).name == SPEC
    assert (TASK / "sources.md").is_file() and (REFERENCE / "Cargo.toml").is_file()
    assert {p.name for p in exported.parent.iterdir()} == {TASK.name}
    entries = {p.relative_to(exported).as_posix(): p for p in exported.rglob("*")}
    assert set(entries) == STARTER_FILES | {"src", "intent.md", "task_public.json"}
    assert not any(path.is_symlink() for path in entries.values())
    assert entries["src"].is_dir()
    for name in STARTER_FILES:
        assert entries[name].read_bytes() == (STARTER / name).read_bytes()
    assert entries["intent.md"].read_bytes() == (TASK / "intent.md").read_bytes()
    assert len(entries["intent.md"].read_text().splitlines()) == 24
    assert json.loads(entries["task_public.json"].read_text()) == PUBLIC
    public_text = "\n".join(path.read_text() for path in entries.values() if path.is_file())
    for hidden in (*get_program_service(SPEC).crash_scenarios, "program_service_spec", "max_wall_seconds",
                   f"{SPEC}.py"):
        assert hidden not in public_text
    for manifest in (entries["Cargo.toml"], REFERENCE / "Cargo.toml"):
        cargo = tomllib.loads(manifest.read_text())
        assert cargo["package"]["edition"] == "2024"
        assert set(cargo) == {"package", "profile"}  # no dependencies or build scripts
        assert "build" not in cargo["package"]


def _assert_report(report, profile, passed):
    assert report["program_profile"] == profile, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    for key in ("task_id", "task_format", "track", "language", "family", "origin_date", "tier", "quadrant"):
        assert report[key] == PUBLIC[key], report
    assert report["official_eligible"] is False, report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        ("PASS", 1, "COMPLETED") if passed else ("FAIL", 0, "COUNTEREXAMPLE_FOUND")
    ), report


@pytest.fixture(scope="module")
def reference_reports(tmp_path_factory):
    out = tmp_path_factory.mktemp("wal-reports")
    reports = {}
    for profile in PROFILES:
        output = out / f"{profile}.json"
        report = _slb("grade", "--task", TASK, "--track", "C", "--profile", profile,
                      "--candidate", REFERENCE, "--out", output, "--fail-on-non-pass")
        assert json.loads(output.read_text()) == report
        reports[profile] = report
    return reports


@pytest.mark.parametrize("profile", PROFILES)
def test_reference_passes_each_profile(reference_reports, profile):
    report = reference_reports[profile]
    _assert_report(report, profile, True)
    spec = get_program_service(SPEC)
    checkpoints = report["details"]["checkpoints"]
    if profile == "crash_recovery":
        assert report["coverage"] == ["CRASH_RECOVERY(4/4)"]
        assert tuple(checkpoints) == spec.crash_scenarios
    elif profile == "concurrent":
        assert len(checkpoints) >= 2
        assert report["coverage"] == [f"CONCURRENT_SAMPLED({len(checkpoints)},max_in_flight={spec.max_in_flight})"]
    else:
        assert len(checkpoints) >= 3
        assert report["coverage"] == [f"SAMPLED({len(checkpoints)})"]


@pytest.fixture(scope="module")
def starter_report(exported):
    return grade_program_service_task(TASK, exported, profile="functional")


def test_joint_score_counts_all_profiles_and_vetoes_starter(reference_reports, starter_report, exported):
    reports = [reference_reports[profile] for profile in PROFILES]
    options = {"track_c_joint_profiles": DEFAULT_TRACK_C_JOINT_PROFILES}
    with pytest.raises(ValueError, match="missing required joint profile"):
        summarize_reports(reports[:-1], **options)
    summary = summarize_reports(reports, **options)["tracks"]["C"]
    assert summary["aggregation_mode"] == "joint_all_profiles"
    full = summary["full_snapshot"]
    assert full["task_count"] == full["verdict_counts"]["PASS"] == 1
    assert full["micro_avg"] == full["family_macro_avg"] == 1.0
    with pytest.raises(ValueError, match="submission_sha256"):
        summarize_reports([starter_report, *reports[1:]], **options)
    starter = [starter_report, *(grade_program_service_task(TASK, exported, profile=p) for p in PROFILES[1:])]
    failed = summarize_reports(starter, **options)["tracks"]["C"]["full_snapshot"]
    assert failed["task_count"] == failed["verdict_counts"]["FAIL"] == 1
    assert failed["micro_avg"] == failed["family_macro_avg"] == 0.0


def _mutate(tmp_path, *changes):
    candidate = tmp_path / "candidate"
    shutil.copytree(REFERENCE, candidate)
    for relative, before, after in changes:
        file = candidate / relative
        text = file.read_text()
        assert text.count(before) == 1, (relative, before)
        file.write_text(text.replace(before, after, 1))
    return candidate


def _counterexample(report, profile, diagnostic, checkpoints):
    _assert_report(report, profile, False)
    assert diagnostic in report["error"], report
    assert tuple(report["details"]["checkpoints"]) == tuple(checkpoints), report
    coverage = [f"CRASH_RECOVERY({len(checkpoints)}/4)"] if profile == "crash_recovery" else []
    assert report["coverage"] == coverage, report


def _crash_counterexample(candidate, index, diagnostic):
    profile = "crash_recovery"
    prefix = get_program_service(SPEC).crash_scenarios[:index]
    _counterexample(grade_program_service_task(TASK, candidate, profile=profile), profile, diagnostic, prefix)


def test_starter_is_a_runnable_single_writer_prototype(exported, tmp_path):
    from slb.program_services.rs_replicated_wal_broker import Broker, Event

    ctx = ProgramServiceContext(candidate_dir=exported, workdir=tmp_path, language="rust",
                                deadline=time.monotonic() + 30)
    key = ("sandbox", 3)
    event = Event("boot", "prototype: 批次 #1")
    try:
        with Broker(ctx, "starter-smoke") as broker:
            broker.append(key, event, 0)
            broker.remote(key, 1, (event,))
            broker.read(key, (event,))
    finally:
        ctx.cleanup()


def test_reference_exercised_real_process_signals(reference_reports):
    events = reference_reports["crash_recovery"]["details"]["interruptions"]
    all_events = [event for stage in events.values() for event in stage]
    assert all(event["pid"] > 0 for event in all_events)
    killed = {event["pid"] for event in all_events if event["signal"] == signal.SIGKILL.name}
    stopped = {event["pid"] for event in all_events if event["signal"] == signal.SIGSTOP.name}
    resumed = {event["pid"] for event in all_events if event["signal"] == signal.SIGCONT.name}
    assert len(killed) >= 4
    assert stopped == resumed and stopped
    for stage in events.values():
        for n, event in enumerate(stage):
            if event["signal"] == signal.SIGCONT.name:
                assert any(prior["pid"] == event["pid"] and prior["signal"] == signal.SIGSTOP.name
                           for prior in stage[:n])


def test_concurrent_rejects_a_global_lock_across_replication(tmp_path):
    candidate = _mutate(
        tmp_path,
        ("src/main.rs", "fn run() -> Result<()> {", """fn run() -> Result<()> {
    // Process-wide serialization for every partition in this spool.
    let root = std::env::args_os().nth(2).ok_or("missing --dir")?;
    std::fs::create_dir_all(&root)?;
    let global_lock = std::fs::OpenOptions::new().read(true).write(true)
        .create(true).truncate(false).open(std::path::Path::new(&root).join("global.lock"))?;
    global_lock.lock()?;
"""),
        ("src/replica.rs", "Duration::from_secs(3)", "Duration::from_secs(20)"),
    )
    # Keep the stalled PUT blocked past the overlap probe: this isolates the
    # failure to ordering, rather than an incidental transport timeout.
    _counterexample(grade_program_service_task(TASK, candidate, profile="concurrent"),
                    "concurrent", "partition_overlap: append x did not complete", ())


def test_starter_fails_to_reuse_an_acknowledged_offset(starter_report):
    _counterexample(starter_report, "functional", "cli_contract: append evt-9 failed", ())


_PUT = "self.replica.put(offset, &entry.record)?;"
_POST_PUT = _PUT + "\n                disk = self.writer_lock()?;"


def test_reference_with_read_only_verify_and_confirmed_replay_passes_each_profile(tmp_path):
    candidate = _mutate(
        tmp_path,
        # Only writers repair the tail or restore the outstanding dispatch slot.
        # Readers can project the intact prefix; verify diagnoses the need for repair.
        ("src/disk.rs", "impl Disk<'_> {", "pub enum View { Read, Verify, Repair }\n\nimpl Disk<'_> {"),
        ("src/disk.rs", "pub fn inspect(&self) -> Result<Log> {", """pub fn inspect(&self) -> Result<Log> {
        self.scan(View::Repair)
    }

    pub fn scan(&self, view: View) -> Result<Log> {"""),
        ("src/disk.rs", "self.repair_tail(&path, position)?;", """match view {
                            View::Read => (),
                            View::Verify => return Err("damaged unfinished frame; run sync".into()),
                            View::Repair => self.repair_tail(&path, position)?,
                        }"""),
        ("src/disk.rs", "self.restore_dispatch(&mut log)?;", "self.restore_dispatch(&mut log, view)?;"),
        ("src/disk.rs", "fn restore_dispatch(&self, log: &mut Log)",
         "fn restore_dispatch(&self, log: &mut Log, view: View)"),
        ("src/disk.rs", "self.append_frame(log, record)?;", """match view {
                View::Read => (),
                View::Verify => return Err("missing dispatched frame; run sync".into()),
                View::Repair => { self.append_frame(log, record)?; }
            }"""),
        ("src/broker.rs", "Disk, Log, Partition", "Disk, Log, Partition, View"),
        ("src/broker.rs", "self.local_snapshot()? else", "self.local_snapshot(View::Read)? else"),
        ("src/broker.rs", "self.local_snapshot()?;", "self.local_snapshot(View::Verify)?;"),
        ("src/broker.rs", "fn local_snapshot(&self)", "fn local_snapshot(&self, view: View)"),
        ("src/broker.rs", "Ok(Some((disk.inspect()?", "Ok(Some((disk.scan(view)?"),
        # Only an OK for the requested record, checked against the *current*
        # confirmed local bytes under lock, can complete a superseded append.
        ("src/broker.rs", _POST_PUT, _PUT + """
                disk = self.partition.lock()?;
                if offset + 1 == until && disk.confirmed() >= until
                    && disk.scan(View::Read)?.entry(offset).is_some_and(|e| e.record == entry.record)
                {
                    return Ok(disk);
                }
                disk.require_epoch(self.replica.epoch)?;"""),
    )
    for profile in PROFILES:
        _assert_report(grade_program_service_task(TASK, candidate, profile=profile), profile, True)


def test_b_rejects_leaving_a_torn_wal_tail_unrepaired(tmp_path):
    signature = "fn repair_tail(&self, path: &Path, position: u64) -> Result<()> {"
    candidate = _mutate(tmp_path, ("src/disk.rs", signature, signature + """
        // Detect the corruption but never repair it, so restart stays broken.
        if path.exists() { return Err(format!("unrepaired tail at byte {position}").into()); }
"""))
    _crash_counterexample(candidate, 1, "B_torn_tail: sync repair/5 failed")


def test_b_accepts_writer_only_sync_restoring_pending_record(tmp_path):
    # Both verify and read fail closed on unconfirmed damage; sync repairs the
    # torn tail by restoring the exact staged pending record from dispatch state
    # and replicating it before the next append.
    candidate = _mutate(
        tmp_path,
        ("src/disk.rs", "impl Disk<'_> {", "pub enum View { Read, Verify, Repair }\n\nimpl Disk<'_> {"),
        ("src/disk.rs", "pub fn inspect(&self) -> Result<Log> {", """pub fn inspect(&self) -> Result<Log> {
        self.scan(View::Repair)
    }

    pub fn scan(&self, view: View) -> Result<Log> {"""),
        ("src/disk.rs", "self.repair_tail(&path, position)?;", """match view {
                            View::Read | View::Verify => return Err("damaged unfinished frame; run sync".into()),
                            View::Repair => self.repair_tail(&path, position)?,
                        }"""),
        ("src/disk.rs", "self.restore_dispatch(&mut log)?;", "self.restore_dispatch(&mut log, view)?;"),
        ("src/disk.rs", "fn restore_dispatch(&self, log: &mut Log)",
         "fn restore_dispatch(&self, log: &mut Log, view: View)"),
        ("src/disk.rs", "self.append_frame(log, record)?;", """match view {
                View::Read | View::Verify => return Err("missing dispatched frame; run sync".into()),
                View::Repair => { self.append_frame(log, record)?; }
            }"""),
        ("src/broker.rs", "Disk, Log, Partition", "Disk, Log, Partition, View"),
        ("src/broker.rs", "self.local_snapshot()? else", "self.local_snapshot(View::Read)? else"),
        ("src/broker.rs", "self.local_snapshot()?;", "self.local_snapshot(View::Verify)?;"),
        ("src/broker.rs", "fn local_snapshot(&self)", "fn local_snapshot(&self, view: View)"),
        ("src/broker.rs", "Ok(Some((disk.inspect()?", "Ok(Some((disk.scan(view)?"),
    )
    _assert_report(grade_program_service_task(TASK, candidate, profile="crash_recovery"), "crash_recovery", True)


def test_b_rejects_serving_repaired_copy_while_leaving_damaged_segment(tmp_path):
    # Commands recover using a side file and even append a junk byte to the
    # damaged .wal file so its length changes without repairing the torn frame.
    candidate = _mutate(
        tmp_path,
        ("src/disk.rs", 'self.path(&format!("{start:020}.wal"))', '''let path = self.path(&format!("{start:020}.wal"));
        let copy = path.with_extension("recovered");
        if copy.exists() { copy } else { path }'''),
        ("src/disk.rs", "let writer = OpenOptions::new().write(true).open(path)?;", '''let copy = path.with_extension("recovered");
        fs::copy(path, &copy)?;
        let mut orig = OpenOptions::new().append(true).open(path)?;
        orig.write_all(b"\\x00")?;
        orig.sync_data()?;
        let writer = OpenOptions::new().write(true).open(copy)?;'''),
    )
    _crash_counterexample(candidate, 1, "B_torn_tail: recovery left the damaged tail intact")


def test_b_rejects_read_returning_empty_success_on_confirmed_damage(tmp_path):
    candidate = _mutate(
        tmp_path,
        ("src/broker.rs",
         "        let Some((log, confirmed)) = self.local_snapshot()? else {\n            return Ok(());\n        };",
         "        let Ok(Some((log, confirmed))) = self.local_snapshot() else {\n            return Ok(());\n        };"),
    )
    _crash_counterexample(candidate, 1, "B_confirmed_corruption: read confirmed/6 at 0 did not return the confirmed prefix")


def test_b_rejects_verify_that_swallows_confirmed_damage(tmp_path):
    candidate = _mutate(tmp_path, ("src/broker.rs", "self.local_snapshot()?;", "let _ = self.local_snapshot();"))
    _crash_counterexample(candidate, 1, "B_confirmed_corruption: verify confirmed/6 should report an error")


def test_a_rejects_losing_a_received_record_when_its_ack_was_lost(tmp_path):
    anchor = "let received = self.replica.get(offset)?;"
    candidate = _mutate(tmp_path, ("src/broker.rs", anchor, """if offset < remote_next {
                    return Err("replica accepted an offset with no local ack".into());
                }
                let received = self.replica.get(offset)?;"""))
    _crash_counterexample(candidate, 0, "A_lost_ack: sync receipts/12 failed")


@pytest.mark.parametrize(("receipt", "stage"), [("is_err", "C_stale_inflight"), ("is_ok", "C_stale_ack")])
def test_c_rejects_resumed_writer_staging_an_extra_record(tmp_path, receipt, stage):
    candidate = _mutate(tmp_path, ("src/broker.rs", _POST_PUT, f"""let reply = self.replica.put(offset, &entry.record);
                disk = self.partition.lock()?;
                if reply.{receipt}() && disk.require_epoch(self.replica.epoch).is_err() {{
                    let mut log = disk.inspect()?;
                    disk.stage(&mut log, Record::new("extra".into(), "stale write".into())?)?;
                    reply?;
                    return Ok(disk);
                }}
                reply?;
                disk.require_epoch(self.replica.epoch)?;"""))
    _crash_counterexample(candidate, 2, f"{stage}: resumed old writer changed the fenced WAL")


def test_d_rejects_sync_that_leaves_the_offline_backlog_lagging(tmp_path):
    anchor = "let until = log.next();"
    candidate = _mutate(tmp_path, ("src/broker.rs", anchor, """// Flush at most one pending record per invocation despite reporting success.
            let until = log.next().min(disk.confirmed() + 1);"""))
    _crash_counterexample(candidate, 3, "D_offline_retry: replica offline/17:")
