"""Offline certification for the Go WAL key/value compactor CLI task."""

import json
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, _validate_report, summarize_reports
from slb.v2.track_c_program import (
    ProgramServiceContext,
    ProgramServiceTaskBundle,
    export_program_service_task,
    grade_program_service_task,
)


# Standalone second implementation: directory generations, a text pointer,
# sequence-discovered segments, and newline-delimited checksummed frames.
_INDEPENDENT_GO_MOD = 'module independentwal\n\ngo 1.22\n'

_INDEPENDENT_MAIN_GO = r'''package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"syscall"
	"time"
	"unicode/utf8"
)

type pause struct {
	stage string
	delay time.Duration
}

func (p pause) at(stage string) {
	if p.stage == stage {
		fmt.Fprintf(os.Stderr, "paused %s\n", stage)
		time.Sleep(p.delay)
	}
}

func run(args []string) error {
	flags := flag.NewFlagSet("wal-kv", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	dir := flags.String("dir", "", "database directory")
	limit := flags.Int64("segment-bytes", 64<<10, "segment size")
	stage := flags.String("debug-pause", "", "pause stage")
	ms := flags.Int64("debug-pause-ms", -1, "pause milliseconds")
	if err := flags.Parse(args); err != nil {
		return fmt.Errorf("flags: %w", err)
	}
	if *dir == "" {
		return errors.New("--dir is required")
	}
	if *limit <= 0 {
		return errors.New("--segment-bytes must be positive")
	}
	operandCounts := map[string]int{"put": 2, "del": 1, "get": 1, "list": 0, "stats": 0, "verify": 0, "compact": 0}
	argv := flags.Args()
	if len(argv) == 0 {
		return errors.New("expected a command after the flags")
	}
	cmd := argv[0]
	if count, ok := operandCounts[cmd]; !ok {
		return fmt.Errorf("unknown command %q", cmd)
	} else if len(argv) != count+1 {
		return fmt.Errorf("%s requires %d operand(s)", cmd, count)
	}
	if len(argv) > 1 && argv[1] == "" {
		return errors.New("key must not be empty")
	}
	for _, arg := range argv[1:] {
		if !utf8.ValidString(arg) {
			return errors.New("operands must be UTF-8")
		}
	}
	debug := pause{stage: *stage}
	switch *stage {
	case "":
		if *ms != -1 {
			return errors.New("--debug-pause-ms requires --debug-pause")
		}
	case "locked", "append", "compact-data", "compact-publish", "compact-reclaim":
		want := "compact"
		if *stage == "locked" || *stage == "append" {
			want = "put"
		}
		if cmd != want {
			return fmt.Errorf("pause %s requires %s", *stage, want)
		}
		if *ms < 0 || *ms > (1<<63-1)/int64(time.Millisecond) {
			return errors.New("--debug-pause-ms must be a nonnegative duration in range")
		}
		debug.delay = time.Duration(*ms) * time.Millisecond
	default:
		return fmt.Errorf("unknown debug pause stage %q", *stage)
	}

	root, err := filepath.Abs(*dir)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(root, 0700); err != nil {
		return err
	}
	root, err = filepath.EvalSymlinks(root)
	if err != nil {
		return err
	}
	lock, err := os.OpenFile(filepath.Join(root, ".coordination"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return err
	}
	defer lock.Close() // Keep this persistent inode locked until the invocation ends.
	for {
		err = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX)
		if err != syscall.EINTR {
			break
		}
	}
	if err != nil {
		return fmt.Errorf("lock: %w", err)
	}
	debug.at("locked")

	db, err := openDB(root)
	if err != nil {
		return fmt.Errorf("open database: %w", err)
	}
	out := json.NewEncoder(os.Stdout)
	switch cmd {
	case "put", "del":
		// An interrupted initializer may have renamed CURRENT without syncing it.
		if err := syncDir(root); err != nil {
			return err
		}
		return db.append(argv[1:], *limit, debug)
	case "get":
		v, ok := db.live[argv[1]]
		if !ok {
			return fmt.Errorf("key %q not found", argv[1])
		}
		return out.Encode(v)
	case "list":
		return out.Encode(db.live)
	case "stats":
		return out.Encode(map[string]int{"segments": db.last.number, "live_keys": len(db.live)})
	case "verify":
		return out.Encode(map[string]bool{"healthy": true})
	case "compact":
		return db.compact(debug)
	}
	return errors.New("unreachable command")
}

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "wal-kv:", err)
		os.Exit(1)
	}
}
'''

_INDEPENDENT_DATABASE_GO = r'''package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"hash/crc32"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"unicode/utf8"
)

// One atomically replaced text pointer selects a generation directory. Segment
// names, not the manifest, carry rotations. Seals protect segment boundaries.
const manifest = "CURRENT"
const pending = ".current.next"

func syncDir(path string) error {
	d, err := os.Open(path)
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}

func generation(name string) bool {
	n, ok := strings.CutPrefix(name, "gen-")
	if !ok || n == "" {
		return false
	}
	for _, c := range n {
		if c < '0' || c > '9' {
			return false
		}
	}
	return true
}

func reclaim(root, keep string) error {
	entries, err := os.ReadDir(root)
	if err != nil {
		return err
	}
	changed := false
	for _, e := range entries {
		if e.Name() == pending || (e.IsDir() && generation(e.Name()) && e.Name() != keep) {
			if !changed {
				// A predecessor may have died just after rename, before its
				// directory sync. Commit the observed pointer before reclaiming.
				if err := syncDir(root); err != nil {
					return err
				}
			}
			if err := os.RemoveAll(filepath.Join(root, e.Name())); err != nil {
				return err
			}
			changed = true
		}
	}
	if changed {
		return syncDir(root)
	}
	return nil
}

type database struct {
	root, gen string
	live      map[string]string
	last      segment
}

type segment struct {
	number int
	size   int64
	digest uint32
	sealed bool
}

func segmentPath(dir string, n int) string {
	return filepath.Join(dir, fmt.Sprintf("chunk-%08d.log", n))
}

func openDB(root string) (*database, error) {
	d := &database{root: root, live: make(map[string]string)}
	ptr, err := os.ReadFile(filepath.Join(root, manifest))
	if errors.Is(err, fs.ErrNotExist) {
		if err := reclaim(root, ""); err != nil {
			return nil, err
		}
		// Persist the path to the database too, including any newly created
		// ancestors. This also handles a concurrent MkdirAll during bootstrap.
		for p := filepath.Dir(root); ; p = filepath.Dir(p) {
			if err := syncDir(p); err != nil {
				return nil, err
			}
			if p == filepath.Dir(p) {
				break
			}
		}
		if err := d.compact(pause{}); err != nil {
			return nil, err
		}
		return d, nil
	}
	if err != nil {
		return nil, err
	}
	name, ok := strings.CutSuffix(string(ptr), "\n")
	if !ok || !generation(name) {
		return nil, errors.New("invalid generation manifest")
	}
	d.gen = filepath.Join(root, name)
	items, err := os.ReadDir(d.gen)
	if err != nil {
		return nil, err
	}
	var segments []int
	for _, item := range items {
		name := item.Name()
		if strings.HasPrefix(name, "chunk-") && strings.HasSuffix(name, ".log") {
			seq, err := strconv.Atoi(strings.TrimSuffix(strings.TrimPrefix(name, "chunk-"), ".log"))
			if err != nil || seq <= 0 || name != filepath.Base(segmentPath(d.gen, seq)) || !item.Type().IsRegular() {
				return nil, fmt.Errorf("invalid segment entry %q", name)
			}
			segments = append(segments, seq)
		}
	}
	sort.Ints(segments)
	if len(segments) == 0 {
		return nil, errors.New("manifest refers to a generation without segments")
	}
	for i, n := range segments {
		if n != i+1 {
			return nil, fmt.Errorf("missing segment %d before %d", i+1, n)
		}
		active := i == len(segments)-1
		path := segmentPath(d.gen, n)
		s, err := replay(path, n, active, d.live)
		if err != nil {
			return nil, fmt.Errorf("segment %d: %w", n, err)
		}
		d.last = s
	}
	if err := reclaim(root, name); err != nil {
		return nil, err
	}
	return d, nil
}

// The newline terminates a frame; its explicit length also lets us distinguish
// a torn write from a complete frame whose newline byte has been damaged.
const headerBytes = 26

func frame(body []byte) []byte {
	head := []byte(fmt.Sprintf("%016x %08x ", len(body), crc32.ChecksumIEEE(body)))
	return append(append(head, body...), '\n')
}

func decode(line []byte) ([]byte, error) {
	if len(line) < headerBytes+1 || line[16] != ' ' || line[25] != ' ' {
		return nil, errors.New("corrupt frame header")
	}
	size, err := strconv.ParseUint(string(line[:16]), 16, 64)
	if err != nil || size != uint64(len(line)-headerBytes-1) {
		return nil, errors.New("corrupt frame length")
	}
	crc, err := strconv.ParseUint(string(line[17:25]), 16, 32)
	body := line[headerBytes : len(line)-1]
	if err != nil || uint32(crc) != crc32.ChecksumIEEE(body) {
		return nil, errors.New("frame checksum mismatch")
	}
	return body, nil
}

func seal(s segment) []byte {
	return []byte(fmt.Sprintf("!%016x/%08x", s.size, s.digest))
}

func replay(path string, n int, active bool, live map[string]string) (s segment, err error) {
	s.number = n
	mode := os.O_RDONLY
	if active {
		mode = os.O_RDWR
	}
	f, err := os.OpenFile(path, mode, 0)
	if err != nil {
		return s, err
	}
	defer f.Close()
	r := bufio.NewReader(f)
	for {
		line, err := r.ReadBytes('\n')
		if err == io.EOF && len(line) == 0 {
			break
		}
		if s.sealed {
			return s, errors.New("unexpected data after segment seal")
		}
		if err == io.EOF {
			if !active {
				return s, errors.New("incomplete frame in sealed segment")
			}
			if len(line) >= headerBytes {
				size, lengthErr := strconv.ParseUint(string(line[:16]), 16, 64)
				if lengthErr != nil || line[16] != ' ' || line[25] != ' ' {
					return s, errors.New("invalid active frame header")
				}
				if uint64(len(line)-headerBytes) > size {
					return s, errors.New("corrupt active frame terminator")
				}
			}
			if err := f.Truncate(s.size); err != nil {
				return s, err
			}
			if err := f.Sync(); err != nil {
				return s, err
			}
			break
		}
		if err != nil {
			return s, err
		}
		body, err := decode(line)
		if err != nil {
			return s, err
		}
		if len(body) > 0 && body[0] == '!' {
			if !bytes.Equal(body, seal(s)) {
				return s, errors.New("segment seal mismatch")
			}
			s.sealed = true
		} else {
			var record []string
			if !utf8.Valid(body) || json.Unmarshal(body, &record) != nil ||
				len(record) < 1 || len(record) > 2 || record[0] == "" {
				return s, errors.New("invalid WAL record")
			}
			if len(record) == 1 {
				delete(live, record[0])
			} else {
				live[record[0]] = record[1]
			}
		}
		s.digest = crc32.Update(s.digest, crc32.IEEETable, line)
		s.size += int64(len(line))
	}
	if !active && !s.sealed {
		return s, errors.New("missing segment seal")
	}
	if active && s.sealed {
		return s, f.Sync()
	}
	return s, nil
}

func recordFrame(parts []string) []byte {
	// With string operands alone, Marshal cannot fail.
	raw, _ := json.Marshal(parts)
	return frame(raw)
}

func writeSynced(f *os.File, data []byte) error {
	if _, err := f.Write(data); err != nil {
		return err
	}
	return f.Sync()
}

func sealFile(path string, s segment) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_APPEND, 0)
	if err != nil {
		return err
	}
	defer f.Close()
	if err := writeSynced(f, frame(seal(s))); err != nil {
		return err
	}
	return f.Close()
}

func (d *database) append(parts []string, max int64, debug pause) error {
	line := recordFrame(parts)
	s := d.last
	path := segmentPath(d.gen, s.number)
	if s.sealed || (s.size != 0 && int64(len(line)) > max-s.size) {
		if !s.sealed {
			if err := sealFile(path, s); err != nil {
				return err
			}
		}
		path = segmentPath(d.gen, s.number+1)
		f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		if err != nil {
			return err
		}
		if err := f.Close(); err != nil {
			return err
		}
	}
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_APPEND, 0)
	if err != nil {
		return err
	}
	defer f.Close()
	if debug.stage == "append" {
		mid := len(line) / 2
		if err := writeSynced(f, line[:mid]); err != nil {
			return err
		}
		if err := syncDir(d.gen); err != nil {
			return err
		}
		debug.at("append")
		line = line[mid:]
	}
	if err := writeSynced(f, line); err != nil {
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	return syncDir(d.gen)
}

func writeReplacement(dir string, live map[string]string, debug pause) (s segment, err error) {
	s.number = 1
	f, err := os.OpenFile(segmentPath(dir, 1), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return s, err
	}
	defer f.Close()
	keys := make([]string, 0, len(live))
	for k := range live {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for i, k := range keys {
		line := recordFrame([]string{k, live[k]})
		if _, err := f.Write(line); err != nil {
			return s, err
		}
		s.size += int64(len(line))
		s.digest = crc32.Update(s.digest, crc32.IEEETable, line)
		if i == 0 && debug.stage == "compact-data" {
			if err := f.Sync(); err != nil {
				return s, err
			}
			debug.at("compact-data")
		}
	}
	if err := f.Sync(); err != nil {
		return s, err
	}
	if len(keys) == 0 {
		debug.at("compact-data")
	}
	return s, f.Close()
}

func stageManifest(path, name string) error {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	defer f.Close()
	if err := writeSynced(f, []byte(name+"\n")); err != nil {
		return err
	}
	return f.Close()
}

func (d *database) compact(debug pause) error {
	gen, err := os.MkdirTemp(d.root, "gen-")
	if err != nil {
		return err
	}
	s, err := writeReplacement(gen, d.live, debug)
	if err != nil {
		return err
	}
	if err := syncDir(gen); err != nil {
		return err
	}
	// The pointer may be selected immediately after rename; make sure that
	// recovery can find the replacement generation even before that rename.
	if err := syncDir(d.root); err != nil {
		return err
	}
	name := filepath.Base(gen)
	temp := filepath.Join(d.root, pending)
	if err := stageManifest(temp, name); err != nil {
		return err
	}
	debug.at("compact-publish")
	if err := os.Rename(temp, filepath.Join(d.root, manifest)); err != nil {
		return err
	}
	if err := syncDir(d.root); err != nil {
		return err
	}
	debug.at("compact-reclaim")
	if err := reclaim(d.root, name); err != nil {
		return err
	}
	d.gen, d.last = gen, s
	return nil
}
'''


def _write_independent(project: Path):
    project.mkdir(parents=True, exist_ok=True)
    (project / "go.mod").write_text(_INDEPENDENT_GO_MOD, encoding="utf-8")
    (project / "main.go").write_text(_INDEPENDENT_MAIN_GO, encoding="utf-8")
    (project / "database.go").write_text(_INDEPENDENT_DATABASE_GO, encoding="utf-8")


# Offline acceptance of the public task bundle and its independent controls.

_WAL_PROFILES = ("functional", "concurrent", "crash_recovery")
_WAL_FUNCTIONAL = ("kv_round_trip", "rotation", "compaction_state", "reclamation", "crc_integrity")
_WAL_CONCURRENT = ("publication_race", "rotating_writers", "competing_compactors")
_WAL_CRASH_STAGES = ("append", "compact-data", "compact-publish", "compact-reclaim", "locked")
_WAL_TASK = Path(__file__).resolve().parents[1] / "examples/tasks_v2_2/c22_go_wal_kv_compactor_cli"
_WAL_STARTER = _WAL_TASK / "starter"
_WAL_REFERENCE = _WAL_TASK / "reference"
_WAL_PUBLIC = {
    "task_format": "v2_cli_daemon",
    "track": "C",
    "task_id": _WAL_TASK.name,
    "language": "go",
    "origin_date": "2026-11-26",
    "family": "wal_kv_compactor_cli",
    "tier": 3,
    "quadrant": "system_tools_lang",
    "required_profiles": list(_WAL_PROFILES),
    "spec_file": "intent.md",
}
_WAL_STARTER_FILES = {"go.mod", "main.go", "store.go", "wal.go"}


def _assert_wal_export(exported, metadata):
    assert metadata == _WAL_PUBLIC
    assert not exported.is_symlink()
    entries = {p.relative_to(exported).as_posix(): p for p in exported.rglob("*")}
    starter = {p.relative_to(_WAL_STARTER).as_posix(): p for p in _WAL_STARTER.rglob("*")}
    assert {name for name, p in starter.items() if p.is_file()} == _WAL_STARTER_FILES
    assert set(entries) == {*starter, "intent.md", "task_public.json"}
    for name, source in starter.items():
        path = entries[name]
        assert not source.is_symlink() and not path.is_symlink(), name
        assert path.is_dir() == source.is_dir(), name
        if source.is_file():
            assert path.read_bytes() == source.read_bytes(), name
    for name in ("intent.md", "task_public.json"):
        assert entries[name].is_file() and not entries[name].is_symlink(), name
    assert entries["intent.md"].read_bytes() == (_WAL_TASK / "intent.md").read_bytes()
    assert json.loads(entries["task_public.json"].read_bytes()) == _WAL_PUBLIC
    for name, path in entries.items():
        if path.is_file():
            assert not re.search(
                r"grade_program_service|get_program_service|program_service_spec|private_anchor|"
                r"max_wall_seconds|max_in_flight|CandidateProgramError|slb\.program_services|"
                r"CRASH_RECOVERY\(|CONCURRENT_SAMPLED\(|(?:^|/)reference/|tests/test_",
                path.read_text(encoding="utf-8"),
            ), name


@pytest.fixture(scope="module")
def wal_public_export(tmp_path_factory):
    base = tmp_path_factory.mktemp("wal-public")
    metadata = _wal_slb("export", "--task", _WAL_TASK, "--out", base)
    exported = base / _WAL_TASK.name
    assert metadata.pop("export_dir") == str(exported.resolve())
    assert list(base.iterdir()) == [exported]
    _assert_wal_export(exported, metadata)
    return exported


def test_wal_public_export_contains_the_exact_intent_and_starter(wal_public_export, tmp_path):
    exported = tmp_path / "via-library"
    public = export_program_service_task(_WAL_TASK, exported)
    _assert_wal_export(exported, public)
    assert (wal_public_export / "task_public.json").read_bytes() == (exported / "task_public.json").read_bytes()


@pytest.mark.parametrize("private_detail", [
    r"\b(?:flock|fcntl|fsync|fdatasync|rename|syscall|O_EXCL|LOCK_EX|MkdirAll|mutex|lockfiles?)\b"
    r"|\b\w+\.(?:wal|lock|tmp)\b|\bmanifest\.json\b",
    r"\b(?:grader|verifier|SIGKILL|crash_recovery|st_blocks|max_in_flight|termination_reason)\b",
    r"\b\d+(?:\.\d+)?\s*(?:ms|s|seconds?|minutes?|bytes?|ki?b|mi?b|gi?b|percent)\b",
    r"^\s*(?:```|~~~|\|.*\|\s*$)",
], ids=["mechanism", "private-harness", "numeric-threshold", "recipe-format"])
def test_wal_intent_exposes_cli_not_storage_recipes(private_detail):
    intent = (_WAL_TASK / "intent.md").read_text(encoding="utf-8")
    assert not re.search(private_detail, intent, re.MULTILINE | re.IGNORECASE)


def test_wal_exported_starter_builds_and_round_trips_put_get(wal_public_export, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    ctx = ProgramServiceContext(
        candidate_dir=wal_public_export, workdir=work, language="go", deadline=time.monotonic() + 45,
    )
    try:
        binary = ctx.build_go_binary()
        argv = [str(binary), "--dir", str(work / "space in path" / "first DB")]
        key, value = "调度/键🚦", "line one\nline two with \\ and \"quotes\""
        put = ctx.run_raw([*argv, "put", key, value])
        assert (put.returncode, put.stdout, put.stderr) == (0, "", ""), put
        get = ctx.run_raw([*argv, "get", key])
        assert (get.returncode, get.stderr) == (0, ""), get
        assert json.loads(get.stdout) == value
    finally:
        ctx.cleanup()


def _wal_slb(*args, expected_returncode=0):
    result = subprocess.run(
        [str(Path(sys.executable).with_name("slb")), *map(str, args)],
        text=True, encoding="utf-8", capture_output=True,
        timeout=ProgramServiceTaskBundle.load(_WAL_TASK).max_wall_seconds + 15,
    )
    assert result.returncode == expected_returncode, (result.args, result.stdout, result.stderr)
    return json.loads(result.stdout)


def _wal_cli_grade(candidate, profile, out, expected_returncode=0):
    report = _wal_slb(
        "grade", "--task", _WAL_TASK, "--candidate", candidate,
        "--profile", profile, "--out", out, "--fail-on-non-pass",
        expected_returncode=expected_returncode,
    )
    assert json.loads(out.read_bytes()) == report
    return report


def _assert_wal_report(report, profile, verdict):
    for key in ("task_id", "track", "task_format", "language"):
        assert report[key] == _WAL_PUBLIC[key], report
    assert report["official_eligible"] is False, report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert report["program_profile"] == profile, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert (report["verdict"], report["termination_reason"], report["score"]) == (
        ("PASS", "COMPLETED", 1) if verdict == "PASS" else ("FAIL", "COUNTEREXAMPLE_FOUND", 0)
    ), report.get("error", report)
    _validate_report(report, 1)


def _assert_wal_interruptions(report, stages):
    assert report["details"]["interruptions"] == dict.fromkeys(stages, -signal.SIGKILL), report


def _assert_wal_profile_pass(report, profile):
    _assert_wal_report(report, profile, "PASS")
    checkpoints = report["details"]["checkpoints"]
    if profile == "functional":
        assert checkpoints == list(_WAL_FUNCTIONAL), report
        assert report["coverage"] == ["SAMPLED(5)"], report
    elif profile == "concurrent":
        assert checkpoints == list(_WAL_CONCURRENT), report
        assert report["coverage"] == ["CONCURRENT_SAMPLED(3,max_in_flight=8)"], report
    else:
        assert checkpoints == list(_WAL_CRASH_STAGES), report
        assert report["coverage"] == ["CRASH_RECOVERY(5/5)"], report
        _assert_wal_interruptions(report, _WAL_CRASH_STAGES)
        assert report["details"]["tail_repairs"] == ["truncated", "damaged-half-frame"], report


@pytest.fixture(scope="module")
def wal_reference_reports(tmp_path_factory):
    out = tmp_path_factory.mktemp("wal-reference-reports")
    return {
        profile: _wal_cli_grade(_WAL_REFERENCE, profile, out / f"{profile}.json")
        for profile in _WAL_PROFILES
    }


@pytest.mark.parametrize("profile", _WAL_PROFILES)
def test_wal_primary_reference_passes_through_cli(wal_reference_reports, profile):
    _assert_wal_profile_pass(wal_reference_reports[profile], profile)


@pytest.fixture(scope="module")
def wal_starter_reports(tmp_path_factory):
    out = tmp_path_factory.mktemp("wal-starter-reports")
    return {
        profile: _wal_cli_grade(_WAL_STARTER, profile, out / f"{profile}.json", expected_returncode=1)
        for profile in _WAL_PROFILES
    }


def _assert_wal_counterexample(report, profile, diagnostic, *, message=None):
    _assert_wal_report(report, profile, "FAIL")
    assert report["error"].startswith(f"[{diagnostic}] "), report
    if message is not None:
        assert message in report["error"], report


@pytest.mark.parametrize(("profile", "diagnostic"), [
    ("functional", "compaction_state"),
    ("concurrent", "acknowledged_writes"),
    ("crash_recovery", "append"),
])
def test_wal_starter_fails_by_behavior(wal_starter_reports, profile, diagnostic):
    report = wal_starter_reports[profile]
    _assert_wal_counterexample(report, profile, diagnostic)
    if profile == "functional":
        assert report["details"]["checkpoints"] == list(_WAL_FUNCTIONAL[:2]), report
    elif profile == "concurrent":
        assert not report["details"]["checkpoints"], report
    else:
        assert report["coverage"] == ["CRASH_RECOVERY(0/5)"], report
        assert not report["details"]["checkpoints"], report
        _assert_wal_interruptions(report, ("append",))


@pytest.fixture(scope="module")
def wal_independent_reference(tmp_path_factory):
    project = tmp_path_factory.mktemp("wal-independent-reference")
    _write_independent(project)
    return project


@pytest.mark.parametrize("profile", _WAL_PROFILES)
def test_wal_independent_reference_passes(wal_independent_reference, profile):
    report = grade_program_service_task(_WAL_TASK, wal_independent_reference, profile=profile)
    _assert_wal_profile_pass(report, profile)


def test_wal_joint_score_requires_all_profiles(wal_reference_reports, wal_starter_reports):
    reports = [wal_reference_reports[profile] for profile in _WAL_PROFILES]
    options = {"track_c_joint_profiles": DEFAULT_TRACK_C_JOINT_PROFILES}
    with pytest.raises(ValueError, match="missing required joint profile"):
        summarize_reports(reports[:-1], **options)
    track = summarize_reports(reports, **options)["tracks"]["C"]
    assert track["aggregation_mode"] == "joint_all_profiles"
    assert track["required_profiles"] == list(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert track["full_snapshot"]["task_count"] == 1
    assert track["full_snapshot"]["micro_avg"] == track["full_snapshot"]["family_macro_avg"] == 1.0
    assert set(track["by_profile"]) == set(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert all(p["full_snapshot"]["micro_avg"] == 1.0 for p in track["by_profile"].values())
    for i, profile in enumerate(_WAL_PROFILES):
        veto = reports.copy()
        veto[i] = wal_starter_reports[profile]
        with pytest.raises(ValueError, match="submission_sha256"):
            summarize_reports(veto, **options)
    joint = summarize_reports(list(wal_starter_reports.values()), **options)["tracks"]["C"]["full_snapshot"]
    assert joint["task_count"] == 1 and joint["micro_avg"] == 0.0
    assert joint["verdict_counts"]["FAIL"] == 1


def _mutate_wal_reference(tmp_path, *changes):
    mutant = tmp_path / "mutant"
    shutil.copytree(_WAL_REFERENCE, mutant)
    for name, original, replacement in changes:
        path = mutant / name
        before = path.read_text(encoding="utf-8")
        assert original != replacement and before.count(original) == 1, (name, original)
        path.write_text(before.replace(original, replacement), encoding="utf-8")
    return mutant



@pytest.mark.parametrize(("changes", "rule", "finished", "message"), [
    pytest.param(
        (("store.go", "return activeBytes > 0 && frameBytes > limit-activeBytes", "return false"),),
        "rotation", 1, "each oversized record needs its own segment", id="rotation-disabled",
    ),
    # Skip deletions only for compaction; ordinary reads still see the tombstones.
    pytest.param((
        ("main.go", "openStore(root, exclusive)", 'openStore(root, exclusive, command == "compact")'),
        ("store.go", "func openStore(root string, exclusive bool)", "func openStore(root string, exclusive, compacting bool)"),
        ("store.go", "readSegment(path, segment.SealedBytes, s.apply)",
         "readSegment(path, segment.SealedBytes, func(r record) {\n"
         "\t\t\tif !compacting || r.op != opDelete { s.apply(r) }\n\t\t})"),
    ), "compaction_state", 2, "unexpected=['retired']", id="compaction-ignores-tombstones"),
])
def test_wal_rejects_functional_mutations(tmp_path, changes, rule, finished, message):
    mutant = _mutate_wal_reference(tmp_path, *changes)
    report = grade_program_service_task(_WAL_TASK, mutant, profile="functional")
    _assert_wal_counterexample(report, "functional", rule, message=message)
    assert report["details"]["checkpoints"] == list(_WAL_FUNCTIONAL[:finished]), report


def test_wal_rejects_interruption_during_in_place_manifest_write(tmp_path):
    # Complete the same manifest write and sync when not killed. The regression
    # is that the old manifest is truncated before the new one is committed.
    atomic = '''pause.wait("compact-publish")
	if err := s.publishManifest(staged); err != nil {
		return err
	}'''
    in_place = '''data, err := os.ReadFile(staged)
	if err != nil {
		return err
	}
	current, err := os.OpenFile(filepath.Join(s.root, manifestName), os.O_WRONLY|os.O_TRUNC, 0600)
	if err != nil {
		return err
	}
	mid := len(data) / 2
	if _, err := current.Write(data[:mid]); err != nil {
		current.Close()
		return err
	}
	if err := current.Sync(); err != nil {
		current.Close()
		return err
	}
	pause.wait("compact-publish")
	if _, err := current.Write(data[mid:]); err != nil {
		current.Close()
		return err
	}
	if err := syncAndClose(current); err != nil {
		return err
	}
	if err := os.Remove(staged); err != nil {
		return err
	}
	if err := syncDir(s.root); err != nil {
		return err
	}'''
    mutant = _mutate_wal_reference(tmp_path, ("compact.go", atomic, in_place))
    _assert_wal_profile_pass(grade_program_service_task(_WAL_TASK, mutant, profile="functional"), "functional")
    report = grade_program_service_task(_WAL_TASK, mutant, profile="crash_recovery")
    _assert_wal_counterexample(report, "crash_recovery", "compact-publish", message="verify exited 1:")
    assert "read manifest: unexpected EOF" in report["error"], report
    assert report["coverage"] == ["CRASH_RECOVERY(2/5)"], report
    assert report["details"]["checkpoints"] == list(_WAL_CRASH_STAGES[:2]), report
    _assert_wal_interruptions(report, _WAL_CRASH_STAGES[:3])



def test_wal_rejects_complete_payload_with_unchecked_crc(tmp_path):
    # Keep headers, lengths, framing, and writes unchanged. The grader alters
    # one value byte without breaking the frame syntax or UTF-8.
    mutant = _mutate_wal_reference(tmp_path, (
        "frame.go",
        "if binary.LittleEndian.Uint32(crc[:]) != crc32.ChecksumIEEE(data) {",
        "if false {",
    ))
    report = grade_program_service_task(_WAL_TASK, mutant, profile="functional")
    _assert_wal_counterexample(
        report, "functional", "crc_integrity",
        message=("verify on corrupted complete active record: expected nonzero exit "
                 "with a diagnostic and no stdout, got exit 0"),
    )
    assert report["details"]["checkpoints"] == list(_WAL_FUNCTIONAL[:-1]), report


def test_wal_rejects_compaction_without_exclusive_access(tmp_path):
    # Keep normal appends and maintenance under their usual locks; only a
    # compactor no longer takes part in coordination.
    mutant = _mutate_wal_reference(tmp_path, (
        "main.go",
        "guard, err := takeLock(root, exclusive)",
        'guard, err := takeLock(root, exclusive, command != "compact")',
    ), (
        "lock.go",
        "func takeLock(root string, exclusive bool)",
        "func takeLock(root string, exclusive, coordinated bool)",
    ), (
        "lock.go",
        "mode := syscall.LOCK_SH",
        "if !coordinated { return f, nil }\n\tmode := syscall.LOCK_SH",
    ))
    report = grade_program_service_task(_WAL_TASK, mutant, profile="concurrent")
    _assert_wal_counterexample(
        report, "concurrent", "acknowledged_writes", message="compact exited 1:",
    )
    assert "publish manifest:" in report["error"] and "no such file" in report["error"], report
    assert not report["details"]["checkpoints"], report
