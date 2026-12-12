"""Offline acceptance of the local channel hub, including independent controls."""

import json
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, _validate_report, summarize_reports
from slb.v2.track_c_program import ProgramServiceTaskBundle, grade_program_service_task

TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2/c22_ts_live_presence_channel_hub"
STARTER = TASK / "starter"
REFERENCE = TASK / "reference"
PROFILES = ("functional", "concurrent", "crash_recovery")
STARTER_FILES = ("cli.ts", "presence.ts", "store.ts")


@pytest.fixture(scope="module", autouse=True)
def node24():
    node = shutil.which("node")
    assert node, "Node 24 is required on PATH"
    version = subprocess.check_output([node, "--version"], text=True, timeout=10).strip()
    assert re.fullmatch(r"v24\.\d+\.\d+", version), version
    return node


def _slb(*args):
    proc = subprocess.run(
        [str(Path(sys.executable).with_name("slb")), *map(str, args)],
        capture_output=True, text=True, encoding="utf-8",
        timeout=ProgramServiceTaskBundle.load(TASK).max_wall_seconds + 10,
    )
    assert proc.returncode == 0, (proc.args, proc.returncode, proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


@pytest.fixture(scope="module")
def public_export(tmp_path_factory):
    out = tmp_path_factory.mktemp("public-export")
    result = _slb("export", "--task", TASK, "--out", out)
    exported = out / TASK.name
    assert result.pop("export_dir") == str(exported.resolve())
    assert list(out.iterdir()) == [exported]
    return exported, result


def test_public_export_is_exactly_the_intent_and_starter(public_export):
    exported, metadata = public_export
    assert metadata == ProgramServiceTaskBundle.load(TASK).public_metadata() == {
        "task_id": TASK.name,
        "task_format": "v2_cli_daemon",
        "track": "C",
        "language": "typescript",
        "origin_date": "2026-11-26",
        "family": "live_presence_channel_hub",
        "tier": 3,
        "quadrant": "client_interaction",
        "required_profiles": list(PROFILES),
        "spec_file": "intent.md",
    }
    assert not exported.is_symlink()
    entries = {path.relative_to(exported).as_posix(): path for path in exported.rglob("*")}
    assert set(entries) == {*STARTER_FILES, "intent.md", "task_public.json"}
    assert all(path.is_file() and not path.is_symlink() for path in entries.values())
    for name in STARTER_FILES:
        assert entries[name].read_bytes() == (STARTER / name).read_bytes()
    assert entries["intent.md"].read_bytes() == (TASK / "intent.md").read_bytes()
    assert json.loads(entries["task_public.json"].read_bytes()) == metadata

    for name, path in entries.items():
        assert not re.search(
            r"(?:slb[./]|grade_program_service|get_program_service|private_anchor|"
            r"program_service_spec|max_wall_seconds|max_in_flight|CandidateProgramError|"
            r"CRASH_RECOVERY\(|CONCURRENT_SAMPLED\(|\.\./reference/|tests/test_)",
            path.read_text(encoding="utf-8"),
        ), name


def test_intent_does_not_dictate_implementation_or_verifier():
    intent = (TASK / "intent.md").read_text(encoding="utf-8")
    assert not re.search(
        r"\b(?:flock|fsync|rename|mutex|lockfiles?|WAL|journaling|file locks?|"
        r"verifier|grader|SIGKILL|crash_recovery|checkpoints?|before_commit|after_commit)\b|"
        r"--[a-z]|```|^\s*\|.*\|\s*$|\b\d+\s*(?:ms|seconds?|bytes)\b",
        intent, re.IGNORECASE | re.MULTILINE,
    )


def test_exported_starter_works_for_one_window(public_export, tmp_path, node24):
    exported, _ = public_export
    data, channel = tmp_path / "Local rooms", "design/桌面"
    identity = ("--user-id", "Rory", "--session-id", "window-A")

    def call(cmd, *args):
        proc = subprocess.run(
            [node24, "cli.ts", "--data-dir", str(data), cmd, "--channel", channel, *args],
            cwd=exported, capture_output=True, text=True, encoding="utf-8", timeout=10,
        )
        assert proc.returncode == 0, (proc.args, proc.stderr)
        return json.loads(proc.stdout)

    assert call("presence", "--now-ms", "100")["members"] == []
    lease = call("join", *identity, "--now-ms", "100", "--ttl-ms", "10")
    assert lease["expires_at_ms"] == 110
    fence = (*identity, "--epoch", lease["epoch"])
    assert call("heartbeat", *fence, "--now-ms", "104")["expires_at_ms"] == 114
    body_file = tmp_path / "message.txt"
    body = "Agenda 🗓️\r\nBring an idea.  \n"
    body_file.write_bytes(body.encode("utf-8"))
    assert call("publish", *fence, "--now-ms", "105", "--client-msg-id", "first",
                "--body-file", str(body_file))["seq"] == 1
    assert call("leave", *fence, "--now-ms", "106")["left"] is True
    assert call("presence", "--now-ms", "106")["members"] == []
    assert call("resume", "--after-seq", "0")["events"] == [
        {"seq": 1, "user_id": "Rory", "session_id": "window-A", "client_msg_id": "first", "body": body},
    ]
    assert call("resume", "--after-seq", "1")["events"] == []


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


def _mutate(tmp_path, *changes):
    candidate = tmp_path / "mutant"
    shutil.copytree(REFERENCE, candidate)
    for name, original, replacement in changes:
        path = candidate / name
        text = path.read_text(encoding="utf-8")
        assert original != replacement and text.count(original) == 1, (name, original)
        path.write_text(text.replace(original, replacement), encoding="utf-8")
    return candidate


@pytest.fixture(scope="module")
def reference_reports(tmp_path_factory):
    directory = tmp_path_factory.mktemp("reference-grade")
    reports = {}
    for profile in PROFILES:
        out = directory / f"{profile}.json"
        reports[profile] = _slb(
            "grade", "--task", TASK, "--candidate", REFERENCE,
            "--profile", profile, "--out", out, "--fail-on-non-pass",
        )
        assert json.loads(out.read_bytes()) == reports[profile]
    return reports


@pytest.mark.parametrize("profile", PROFILES)
def test_reference_passes_via_grade_cli(reference_reports, profile):
    _assert_profile_pass(reference_reports[profile], profile)


@pytest.mark.parametrize("profile", PROFILES)
def test_independent_reference_passes(independent_reference, profile):
    _assert_profile_pass(grade_program_service_task(TASK, independent_reference, profile=profile), profile)


@pytest.fixture(scope="module")
def starter_reports():
    return {profile: grade_program_service_task(TASK, STARTER, profile=profile) for profile in PROFILES}


def test_joint_scoring_requires_all_three_profiles(reference_reports, starter_reports):
    reports = [reference_reports[p] for p in PROFILES]
    joint = {"track_c_joint_profiles": DEFAULT_TRACK_C_JOINT_PROFILES}
    with pytest.raises(ValueError, match="missing required joint profile"):
        summarize_reports(reports[:-1], **joint)
    summary = summarize_reports(reports, **joint)["tracks"]["C"]
    assert summary["aggregation_mode"] == "joint_all_profiles"
    assert summary["required_profiles"] == list(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert summary["full_snapshot"]["task_count"] == 1
    assert summary["full_snapshot"]["micro_avg"] == summary["full_snapshot"]["family_macro_avg"] == 1.0
    for index, profile in enumerate(PROFILES):
        veto_reports = reports.copy()
        veto_reports[index] = starter_reports[profile]
        with pytest.raises(ValueError, match="submission_sha256"):
            summarize_reports(veto_reports, **joint)
    veto = summarize_reports(list(starter_reports.values()), **joint)["tracks"]["C"]["full_snapshot"]
    assert veto["task_count"] == 1 and veto["micro_avg"] == 0.0
    assert veto["verdict_counts"]["FAIL"] == 1


FUNCTIONAL_CHECKPOINTS = (
    "initial_presence_and_publish", "ttl_and_sweep", "replacement_epoch_fences",
    "scoped_dedup_and_receipts", "leave_and_restart_resume", "bad_args_and_io_errors", "default_wall_clock",
)
CONCURRENT_CHECKPOINTS = (
    "first_access_join_race", "publish_wave_history", "duplicate_retry_race", "contested_join_race",
    "heartbeat_sweep_race", "paused_publish_serialization", "cross_channel_progress",
)
CRASH_CASES = (
    ("before_commit_publish", "before_commit", "publish"),
    ("before_commit_leave", "before_commit", "leave"),
    ("after_commit_publish", "after_commit", "publish"),
    ("after_commit_join", "after_commit", "join"),
)


def _assert_interruptions(report, cases):
    interruptions = report["details"]["interruptions"]
    assert set(interruptions) == {name for name, _, _ in cases}, report
    for name, phase, command in cases:
        evidence = interruptions[name]
        assert evidence["event"] == "commit_pause" and evidence["phase"] == phase, report
        assert evidence["command"] == command and evidence["channel"].strip(), report
        assert evidence["signal"] == "SIGKILL" and evidence["returncode"] == -signal.SIGKILL, report
        assert evidence["stdout_empty"] is True and evidence["pause_ms"] > 0, report


def _assert_profile_pass(report, profile):
    _assert_grade(report, profile, "PASS")
    if profile == "functional":
        checkpoints = FUNCTIONAL_CHECKPOINTS
        coverage = f"SAMPLED({len(checkpoints)})"
    elif profile == "concurrent":
        checkpoints = CONCURRENT_CHECKPOINTS
        coverage = f"CONCURRENT_SAMPLED({len(checkpoints)},max_in_flight=8)"
        assert report["details"]["isolation_probe"]["neighbor_completed_while_paused"] is True, report
    else:
        checkpoints = tuple(name for name, _, _ in CRASH_CASES)
        coverage = f"CRASH_RECOVERY({len(checkpoints)}/{len(checkpoints)})"
        _assert_interruptions(report, CRASH_CASES)
    assert report["details"]["checkpoints"] == list(checkpoints), report
    assert report["coverage"] == [coverage], report


@pytest.mark.parametrize(("profile", "diagnostic"), [
    ("functional", "heartbeat_no_shortening"),
    ("concurrent", "first_access_join_race"),
    ("crash_recovery", "before_commit_publish_visibility"),
])
def test_starter_has_business_or_persistence_counterexample(starter_reports, profile, diagnostic):
    report = starter_reports[profile]
    _assert_grade(report, profile, "FAIL")
    assert report["error"].startswith(diagnostic + ":"), report
    if profile == "functional":
        assert report["details"]["checkpoints"] == list(FUNCTIONAL_CHECKPOINTS[:1]), report
    else:
        assert report["details"]["checkpoints"] == [], report
    if profile == "crash_recovery":
        _assert_interruptions(report, CRASH_CASES[:1])
        assert report["coverage"] == ["CRASH_RECOVERY(0/4)"], report
        assert "IO_ERROR" in report["error"], report


@pytest.mark.parametrize(("diagnostic", "finished", "old", "new"), [
    pytest.param("ttl_exclusive_boundary", 1, "return now < BigInt(member.expiry);",
                 "return now <= BigInt(member.expiry);", id="inclusive-expiry"),
    pytest.param("stale_heartbeat_fence", 2, "member.epoch !== fence.epoch || ",
                 "", id="stale-epoch-allowed"),
    pytest.param("dedup_conflict", 3, "if (duplicate.body !== command.body) {",
                 "if (false) {", id="changed-payload-accepted-as-retry"),
    pytest.param("resume_cursor", 4, "room.events.slice(command.cursor)",
                 "room.events.slice(Math.max(0, command.cursor - 1))", id="cursor-replays-last-seen"),
])
def test_functional_mutants_fail_at_the_changed_invariant(tmp_path, diagnostic, finished, old, new):
    candidate = _mutate(tmp_path, ("presence.ts", old, new))
    report = grade_program_service_task(TASK, candidate, profile="functional")
    _assert_grade(report, "functional", "FAIL")
    assert report["details"]["checkpoints"] == list(FUNCTIONAL_CHECKPOINTS[:finished]), report
    assert report["error"].startswith(diagnostic + ":"), report


def test_concurrent_rejects_serializing_unrelated_channels(tmp_path):
    candidate = _mutate(tmp_path, ("store.ts", "lock: join(dir, `${key}.lock`)", "lock: join(dir, 'hub.lock')"))
    report = grade_program_service_task(TASK, candidate, profile="concurrent")
    _assert_grade(report, "concurrent", "FAIL")
    assert report["details"]["checkpoints"] == list(CONCURRENT_CHECKPOINTS[:5]), report
    assert report["error"].startswith("cross_channel_progress:"), report
    assert "timed out" in report["error"], report


def test_crash_recovery_rejects_in_place_snapshot_write(tmp_path):
    # Without an interruption, the mutant writes and fsyncs the right bytes.
    # An interruption after truncation makes the previous confirmed data unreadable.
    candidate = _mutate(
        tmp_path,
        ("store.ts", "const fd = openSync(stage, 'wx', 0o600);", "const fd = openSync(state, 'w', 0o600);"),
        ("store.ts", "      writeFileSync(fd, JSON.stringify(room), 'utf8');", """      const bytes = Buffer.from(JSON.stringify(room));
      const middle = Math.floor(bytes.length / 2);
      writeFileSync(fd, bytes.subarray(0, middle));
      pause(debug, 'before_commit');
      writeFileSync(fd, bytes.subarray(middle));"""),
        ("store.ts", "    pause(debug, 'before_commit');\n    renameSync(stage, state);\n", ""),
    )
    report = grade_program_service_task(TASK, candidate, profile="crash_recovery")
    _assert_grade(report, "crash_recovery", "FAIL")
    assert report["details"]["checkpoints"] == [], report
    assert report["coverage"] == ["CRASH_RECOVERY(0/4)"], report
    _assert_interruptions(report, CRASH_CASES[:1])
    assert report["error"].startswith("before_commit_publish_visibility:"), report
    assert "IO_ERROR" in report["error"], report


# Independent positive control: immutable journal entries with hard-link
# reservations and replay, rather than the reference's channel snapshots.
# Materialized outside the repository so none of these sources are exported.
_JOURNAL_CLI = r'''
import { createHash, randomUUID } from 'node:crypto';
import { readFileSync, writeSync } from 'node:fs';
import { resolve } from 'node:path';
import { inspect, transact } from './journal.ts';
import type { Pause } from './journal.ts';

type Lease = { user_id: string; session_id: string; epoch: string; expires: string; ttl: number };
type Event = { seq: number; user_id: string; session_id: string; client_msg_id: string; body: string };
type Op = { kind: 'lease'; lease: Lease } | { kind: 'drop'; keys: string[] }
  | { kind: 'message'; event: Event } | { kind: 'replay' };
type Room = { leases: Map<string, Lease>; events: Event[]; retries: Map<string, Event> };
type Decision = { receipt: object; op?: Op };

class Failure extends Error {}
const fail = (code: string): never => { throw new Failure(code); };
const bad = () => fail('BAD_ARGS');
const pair = (a: string, b: string) => JSON.stringify([a, b]);
const live = (m: Lease, now: bigint) => now < BigInt(m.expires);

function apply(room: Room, op: Op) {
  if (op.kind === 'lease') room.leases.set(pair(op.lease.user_id, op.lease.session_id), op.lease);
  if (op.kind === 'drop') for (const key of op.keys) room.leases.delete(key);
  if (op.kind === 'message') {
    const event = op.event;
    room.events.push(event);
    room.retries.set(pair(event.user_id, event.client_msg_id), event);
  }
}

function leaseView(lease: Lease) {
  const { user_id, session_id, epoch, expires } = lease;
  return { user_id, session_id, epoch, expires_at_ms: JSON.rawJSON(expires) };
}

const who = ['--user-id', '--session-id'];
const fenced = [...who, '--epoch'];
const options = new Map([
  ['join', [...who, '--ttl-ms']], ['heartbeat', fenced], ['leave', fenced], ['presence', []],
  ['publish', [...fenced, '--client-msg-id', '--body', '--body-file']], ['sweep', []], ['resume', ['--after-seq']],
]);

function run(argv: string[]) {
  if (argv.length === 1 && argv[0] === '--help') return {
    usage: 'node cli.ts --data-dir DIR COMMAND --channel CHANNEL [value options]',
    commands: Object.fromEntries(options),
  };
  if (argv[0] === '--data-dir') argv = [argv[2], argv[0], argv[1], ...argv.slice(3)];
  const [cmd, ...args] = argv;
  const specific = options.get(cmd) ?? bad();
  const reading = cmd === 'presence' || cmd === 'resume';
  const allowed = new Set(['--data-dir', '--channel', '--now-ms', ...specific,
    ...(reading ? [] : ['--debug-pause-ms', '--debug-phase'])]);
  const flags = new Map<string, string>();
  for (let i = 0; i < args.length; i += 2) {
    const [key, value] = [args[i], args[i + 1]];
    if (value === undefined || !allowed.has(key) || flags.has(key)) bad();
    flags.set(key, value);
  }
  const text = (key: string): string => flags.get(key) || bad();
  function number(key: string, min = 0): number {
    const raw = text(key);
    const n = Number(raw);
    if (/\D/.test(raw) || !Number.isSafeInteger(n) || n < min) bad();
    return n;
  }
  const channel = text('--channel');
  const dir = resolve(text('--data-dir'), createHash('sha256').update(channel).digest('hex'));
  const fixedNow = flags.has('--now-ms') ? number('--now-ms') : undefined;
  const clock = () => BigInt(fixedNow ?? Date.now());
  let debug: Pause | undefined;
  if (flags.has('--debug-pause-ms') || flags.has('--debug-phase')) {
    const phase = flags.get('--debug-phase') ?? 'before_commit';
    if (phase !== 'before_commit' && phase !== 'after_commit') return bad();
    debug = { phase, ms: number('--debug-pause-ms', 1) };
  }
  const empty: Room = { leases: new Map(), events: [], retries: new Map() };
  if (cmd === 'resume') {
    const cursor = number('--after-seq');
    return { channel, events: inspect(dir, empty, apply).events.slice(cursor) };
  }
  if (cmd === 'presence') {
    const room = inspect(dir, empty, apply);
    const now = clock();
    return { channel, members: [...room.leases.values()].filter(m => live(m, now)).map(leaseView) };
  }

  const decide = (fn: (room: Room) => Decision) => ({ channel, ...transact(dir, empty, apply, fn, debug) });
  if (cmd === 'sweep') return decide(room => {
    const now = clock();
    const keys = [...room.leases].filter(([, lease]) => !live(lease, now)).map(([key]) => key);
    return { receipt: { removed: keys.length }, op: { kind: 'drop', keys } };
  });
  const user_id = text('--user-id');
  const session_id = text('--session-id');
  const key = pair(user_id, session_id);
  const change = (lease: Lease): Decision => ({ receipt: leaseView(lease), op: { kind: 'lease', lease } });
  if (cmd === 'join') {
    const ttl = number('--ttl-ms', 1);
    return decide(() => change({ user_id, session_id, epoch: randomUUID(), expires: String(clock() + BigInt(ttl)), ttl }));
  }
  const epoch = text('--epoch');
  const active = (room: Room, now: bigint) => {
    const m = room.leases.get(key);
    if (!m || epoch !== m.epoch || !live(m, now)) return fail('LEASE_INACTIVE');
    return m;
  };
  if (cmd === 'heartbeat') return decide(room => {
    const now = clock();
    const m = active(room, now);
    const next = now + BigInt(m.ttl);
    return change({ ...m, expires: next > BigInt(m.expires) ? String(next) : m.expires });
  });
  if (cmd === 'leave') return decide(room => {
    active(room, clock());
    return { receipt: { user_id, session_id, left: true }, op: { kind: 'drop', keys: [key] } };
  });
  const client_msg_id = text('--client-msg-id');
  if (flags.has('--body') === flags.has('--body-file')) bad();
  const source = flags.has('--body-file') ? text('--body-file') : undefined;
  let body = flags.get('--body');
  return decide(room => {
    active(room, clock());
    body ??= readFileSync(source!, 'utf8');
    const previous = room.retries.get(pair(user_id, client_msg_id));
    if (previous) {
      if (previous.body !== body) fail('MSG_ID_CONFLICT');
      return { receipt: { seq: previous.seq, client_msg_id }, op: debug ? { kind: 'replay' } : undefined };
    }
    const seq = room.events.length + 1;
    return { receipt: { seq, client_msg_id }, op: { kind: 'message', event: { seq, user_id, session_id, client_msg_id, body } } };
  });
}

try { writeSync(1, JSON.stringify(run(process.argv.slice(2))) + '\n'); }
catch (e) {
  writeSync(2, JSON.stringify({ error: e instanceof Failure ? e.message : 'IO_ERROR' }) + '\n');
  process.exitCode = 1;
}
'''

_JOURNAL_JOURNAL = r'''
import { randomUUID } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import {
  closeSync, fsyncSync, linkSync, mkdirSync, openSync, readFileSync, unlinkSync, writeFileSync, writeSync,
} from 'node:fs';
import { dirname, join } from 'node:path';

export type Pause = { ms: number; phase: 'before_commit' | 'after_commit' };
type Owner = { pid: number; birth: string };
type Entry<Op> = { owner: Owner; op: Op };
const errno = (e: unknown) => (e as NodeJS.ErrnoException).code;
const sleeper = new Int32Array(new SharedArrayBuffer(4));
const sleep = (ms: number) => Atomics.wait(sleeper, 0, 0, ms);

function pause(debug: Pause | undefined, phase: Pause['phase']) {
  if (debug?.phase === phase) {
    writeSync(2, JSON.stringify({ event: 'commit_pause', phase }) + '\n');
    sleep(debug.ms);
  }
}

function birth(pid: number): string | undefined {
  if (process.platform === 'linux') {
    try {
      const stat = readFileSync(`/proc/${pid}/stat`, 'utf8');
      const fields = stat.slice(stat.lastIndexOf(')') + 2).trim().split(/\s+/);
      return /^[ZXx]$/.test(fields[0]) ? undefined : fields[19];
    } catch (e) {
      if (errno(e) === 'ENOENT' || errno(e) === 'ESRCH') return undefined;
      throw e;
    }
  }
  // The local macOS host has no /proc. Use stock ps including zombie state,
  // not kill(pid, 0), which also succeeds for interrupted unreaped children.
  const result = spawnSync('/bin/ps', ['-p', String(pid), '-o', 'state=', '-o', 'lstart='], {
    encoding: 'utf8', env: { ...process.env, LC_ALL: 'C', TZ: 'UTC' },
  });
  if (result.error) throw result.error;
  const text = result.stdout.trim();
  if (result.status === 1 && !text && !result.stderr.trim()) return undefined;
  if (result.status !== 0 || !text) throw new Error('cannot inspect reservation owner');
  return text.startsWith('Z') ? undefined : text.replace(/^\S+\s+/, '');
}

function read<T>(path: string): T | undefined {
  try { return JSON.parse(readFileSync(path, 'utf8')) as T; }
  catch (e) { if (errno(e) !== 'ENOENT') throw e; }
}

function syncDir(dir: string) {
  const fd = openSync(dir, 'r');
  try { fsyncSync(fd); } finally { closeSync(fd); }
}

function linkOnce(src: string, dest: string): boolean {
  try { linkSync(src, dest); return true; }
  catch (e) { if (errno(e) !== 'EEXIST') throw e; return false; }
}

// Stage bytes before attempting to claim a name. A killed writer can leave
// unreferenced .stage-* files, but never a partially written log entry.
function install(dir: string, dest: string, value: unknown): boolean {
  const temp = join(dir, `.stage-${randomUUID()}`);
  const fd = openSync(temp, 'wx', 0o600);
  try {
    try { writeFileSync(fd, JSON.stringify(value)); fsyncSync(fd); }
    finally { closeSync(fd); }
    return linkOnce(temp, dest);
  } finally { unlinkSync(temp); }
}

export function inspect<State, Op>(dir: string, state: State, apply: (state: State, op: Op) => void): State {
  for (let n = 1; ; n++) {
    const record = read<Entry<Op> | null>(join(dir, `${n}.done`));
    if (record === undefined) return state;
    if (record !== null) apply(state, record.op);
  }
}

// Immutable per-room slots: contenders race to install reservation n using
// hard-link CAS. Slot n+1 cannot be reserved before n has a terminal outcome.
// A commit links the fully written reservation as n.done. A dead owner's slot
// is resolved with a null record, never by deleting or stealing its reservation.
export function transact<State, Op, R>(
  dir: string, state: State, apply: (state: State, op: Op) => void,
  decide: (state: State) => { receipt: R; op?: Op }, debug?: Pause,
): R {
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  let owner: Owner | undefined;
  let waitingFor: Owner | undefined;
  for (let n = 1; ;) {
    const done = join(dir, `${n}.done`);
    const pending = join(dir, `${n}.pending`);
    const record = read<Entry<Op> | null>(done);
    if (record !== undefined) {
      if (record !== null) apply(state, record.op);
      n++;
      waitingFor = undefined;
      continue;
    }
    waitingFor ??= read<Entry<Op>>(pending)?.owner;
    if (waitingFor) {
      if (birth(waitingFor.pid) !== waitingFor.birth) {
        if (install(dir, done, null)) syncDir(dir);
      } else sleep(10);
      continue;
    }
    const { receipt, op } = decide(state);
    if (op === undefined) {
      // A replay can observe the original process between link and fsync.
      syncDir(dir);
      return receipt;
    }
    if (!owner) {
      const started = birth(process.pid);
      if (!started) throw new Error('cannot identify writer');
      owner = { pid: process.pid, birth: started };
    }
    if (!install(dir, pending, { owner, op })) continue;
    // Sync newly created path components too, including a concurrent mkdir.
    for (let cursor = dir; ; cursor = dirname(cursor)) {
      syncDir(cursor);
      if (cursor === dirname(cursor)) break;
    }
    pause(debug, 'before_commit');
    if (!linkOnce(pending, done)) throw new Error('reservation resolved while its owner was live');
    syncDir(dir);
    pause(debug, 'after_commit');
    return receipt;
  }
}
'''


@pytest.fixture(scope="module")
def independent_reference(tmp_path_factory):
    directory = tmp_path_factory.mktemp("independent-journal")
    (directory / "cli.ts").write_text(_JOURNAL_CLI.lstrip("\n"), encoding="utf-8")
    (directory / "journal.ts").write_text(_JOURNAL_JOURNAL.lstrip("\n"), encoding="utf-8")
    return directory
