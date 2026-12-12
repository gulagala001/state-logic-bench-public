"""Offline Track C certification through the Rust binary, HTTP, and process signals."""

import hashlib
import http.client
import json
import os
import re
import select
import shutil
import subprocess
import sys
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, summarize_reports
from slb.v2.track_c_program import ProgramServiceContext, ProgramServiceTaskBundle, grade_program_service_task

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v2_3/c23_rs_artifact_build_cache_daemon"
STARTER = TASK / "starter"
REFERENCE = TASK / "reference"
SPEC = "rs_artifact_build_cache"
PROFILES = ("functional", "concurrent", "crash_recovery")
CHECKPOINTS = {
    "functional": ("validated_artifacts", "local_and_remote_hits", "quota_and_shared_pins"),
    "concurrent": ("independent_keys", "singleflight", "gc_read_safety"),
    "crash_recovery": ("A_interrupted_write", "B_committed_reply_lost", "C_stale_gc_plan", "D_restart_backlog"),
}
CRASH = CHECKPOINTS["crash_recovery"]
MAX_IN_FLIGHT = 5
COVERAGE = {
    "functional": "SAMPLED(3)",
    "concurrent": f"CONCURRENT_SAMPLED(3,max_in_flight={MAX_IN_FLIGHT})",
    "crash_recovery": "CRASH_RECOVERY(4/4)",
}
STARTER_FILES = {
    "Cargo.toml", "src/main.rs", "src/http.rs", "src/remote.rs", "src/sha256.rs", "src/store.rs",
}
INTERRUPTIONS = {
    CRASH[0]: [("writer", "SIGKILL")],
    CRASH[1]: [("uploader", "SIGKILL")],
    CRASH[2]: [("gc", "SIGSTOP"), ("gc", "SIGCONT"), ("slow-uploader", "SIGSTOP"), ("slow-uploader", "SIGKILL")],
    CRASH[3]: [("outage-daemon", "SIGKILL")],
}
PUBLIC = {
    "task_format": "v2_cli_daemon",
    "track": "C",
    "task_id": TASK.name,
    "language": "rust",
    "origin_date": "2026-11-27",
    "family": "artifact_build_cache",
    "tier": 3,
    "quadrant": "system_tools_lang",
    "required_profiles": list(PROFILES),
    "spec_file": "intent.md",
}


def _slb(*args):
    command = [sys.executable, "-m", "slb.cli", *map(str, args)]
    run = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, f"{run.args}\nstdout: {run.stdout}\nstderr: {run.stderr}"
    return json.loads(run.stdout)


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    out = tmp_path_factory.mktemp("artifact-cache-public")
    dest = out / TASK.name
    assert _slb("export", "--task", TASK, "--track", "C", "--out", out) == {
        **PUBLIC, "export_dir": str(dest.resolve()),
    }
    assert {p.name for p in out.iterdir()} == {TASK.name}
    return dest


def test_registry_and_exact_public_export(exported):
    bundle = ProgramServiceTaskBundle.load(TASK)
    assert bundle.program_service_spec == SPEC and bundle.private_anchor is False
    assert bundle.public_metadata() == PUBLIC
    spec = get_program_service(SPEC)
    assert spec.name == SPEC and spec.crash_scenarios == CRASH and spec.max_in_flight == MAX_IN_FLIGHT
    entries = {p.relative_to(exported).as_posix(): p for p in exported.rglob("*")}
    assert set(entries) == STARTER_FILES | {"intent.md", "task_public.json", "src"}
    assert entries["src"].is_dir() and not entries["src"].is_symlink()
    for name in STARTER_FILES | {"intent.md", "task_public.json"}:
        assert entries[name].is_file() and not entries[name].is_symlink()
    for name in STARTER_FILES:
        assert entries[name].read_bytes() == (STARTER / name).read_bytes()
    assert entries["intent.md"].read_bytes() == (TASK / "intent.md").read_bytes()
    assert 20 <= len(entries["intent.md"].read_text().splitlines()) <= 30
    assert json.loads(entries["task_public.json"].read_bytes()) == PUBLIC
    public_text = "\n".join(p.read_text() for p in entries.values() if p.is_file())
    hidden = (*CRASH, "program_service_spec", "max_wall_seconds", f"{SPEC}.py")
    assert not any(token in public_text for token in hidden)
    for manifest in (entries["Cargo.toml"], REFERENCE / "Cargo.toml"):
        cargo = tomllib.loads(manifest.read_text())
        assert cargo["package"]["name"] == "artifact-cache"
        assert cargo["package"]["edition"] == "2024"
        assert set(cargo) <= {"package", "profile", "bin"}  # no external dependencies
        assert "build" not in cargo["package"]


def test_exported_starter_caches_an_artifact(tmp_path, exported):
    # Use an independent healthy remote and the exported source, not reference helpers.
    # The grader's failure on the starter must be a missing invariant, not broken scaffolding.
    key = "build-result_qa0"
    artifact = bytes(range(256)) + b"\x00object-file\xff"
    digest = hashlib.sha256(artifact).hexdigest()
    header = "X-Artifact-Sha256"
    accepted = threading.Event()

    class Remote(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def reply(self, status, *, size=0, receipt=None):
            self.send_response(status)
            self.send_header("Content-Length", str(size))
            self.send_header("Connection", "close")
            if receipt is not None:
                self.send_header(header, receipt)
            self.end_headers()

        def do_HEAD(self):
            if self.path == f"/cache/{key}" and accepted.is_set():
                self.reply(200, size=len(artifact), receipt=digest)
            else:
                self.reply(404)

        def do_GET(self):
            if self.path == f"/cache/{key}" and accepted.is_set():
                self.reply(200, size=len(artifact), receipt=digest)
                self.wfile.write(artifact)
            else:
                self.reply(404)

        def do_PUT(self):
            if self.path != f"/cache/{key}":
                self.reply(404)
                return
            length = self.headers.get("Content-Length")
            if length != str(len(artifact)) or self.headers.get(header) != digest:
                self.reply(422)
                return
            self.connection.settimeout(5)
            if self.rfile.read(int(length)) != artifact:
                self.reply(422)
                return
            accepted.set()
            self.reply(200, receipt=digest)

    source = shutil.copytree(exported, tmp_path / "candidate")
    ctx = ProgramServiceContext(candidate_dir=source, workdir=tmp_path, language="rust", deadline=time.monotonic() + 45)
    binary = ctx.build_rust_binary("artifact-cache")
    root = tmp_path / "cache"
    root.mkdir()
    with ThreadingHTTPServer(("127.0.0.1", 0), Remote) as remote:
        thread = threading.Thread(target=remote.serve_forever, daemon=True)
        thread.start()
        proc = None
        try:
            proc = ctx.spawn([str(binary), "--root", str(root), "serve", "--listen", "127.0.0.1:0",
                              "--remote", f"http://127.0.0.1:{remote.server_port}"])
            assert proc.stdout is not None
            fd = proc.stdout.fileno()
            banner = bytearray()
            startup_deadline = time.monotonic() + 8
            while b"\n" not in banner:
                assert select.select([fd], [], [], max(0, startup_deadline - time.monotonic()))[0], (
                    "starter did not flush its LISTEN banner"
                )
                chunk = os.read(fd, 128)
                assert chunk, "starter exited without a complete LISTEN banner"
                banner.extend(chunk)
                assert len(banner) <= 128, banner
            match = re.fullmatch(rb"LISTEN 127\.0\.0\.1:([0-9]+)\n", banner)
            assert match, banner
            port = int(match[1])
            assert 0 < port <= 65535, banner

            def request(method, path, body=None, headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(method, path, body=body, headers={"Connection": "close", **(headers or {})})
                    res = conn.getresponse()
                    return res.status, res.getheader(header), res.read()
                finally:
                    conn.close()

            assert request("GET", "/health")[0] == 200
            assert request("GET", "/cache/absent")[0] == 404
            status, _, _ = request("PUT", f"/cache/{key}", artifact, {header: digest})
            assert 200 <= status < 300, status
            assert request("GET", f"/cache/{key}") == (200, digest, artifact)
            assert accepted.wait(timeout=8), "starter did not send the artifact to the healthy remote"
        finally:
            ctx.cleanup()
            if proc is not None:
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
            remote.shutdown()
            thread.join(timeout=5)


def _grade(candidate, profile):
    report = grade_program_service_task(TASK, candidate, profile=profile)
    for key in ("task_id", "task_format", "track", "language", "family", "origin_date", "tier", "quadrant"):
        assert report[key] == PUBLIC[key], report
    assert report["program_profile"] == profile, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert report["official_eligible"] is False, report
    return report


@pytest.fixture(scope="module")
def reference_reports():
    reports = {}

    def get(profile):
        if profile not in reports:
            reports[profile] = _grade(REFERENCE, profile)
        return reports[profile]

    return get


def _assert_interruptions(report, expected):
    events = report["details"]["interruptions"]
    assert {case: [tuple(event) for event in trace] for case, trace in events.items()} == expected, report


@pytest.mark.parametrize("profile", PROFILES)
def test_reference_passes_profile(reference_reports, profile):
    report = reference_reports(profile)
    assert (report["verdict"], report["score"], report["termination_reason"]) == ("PASS", 1, "COMPLETED"), report
    assert "error" not in report, report
    assert report["details"]["checkpoints"] == list(CHECKPOINTS[profile]), report
    assert report["coverage"] == [COVERAGE[profile]], report
    if profile == "crash_recovery":
        _assert_interruptions(report, INTERRUPTIONS)


def _counterexample(report, profile, diagnostic, checkpoints=()):
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        "FAIL", 0, "COUNTEREXAMPLE_FOUND",
    ), report
    assert diagnostic in report["error"], report
    assert report["details"]["checkpoints"] == list(checkpoints), report
    assert report["coverage"] == ([f"CRASH_RECOVERY({len(checkpoints)}/4)"] if profile == "crash_recovery" else []), report


@pytest.fixture(scope="module")
def starter_report(exported):
    return _grade(exported, "functional")


def test_starter_wrong_digest_is_a_concrete_counterexample(starter_report):
    _counterexample(starter_report, "functional", "functional: wrong digest was accepted")


def test_joint_score_requires_all_profiles_and_vetoes_a_counterexample(reference_reports, starter_report, exported):
    reports = [reference_reports(profile) for profile in PROFILES]
    config = {"track_c_joint_profiles": DEFAULT_TRACK_C_JOINT_PROFILES}
    with pytest.raises(ValueError, match="missing required joint profile"):
        summarize_reports(reports[:-1], **config)
    joint = summarize_reports(reports, **config)["tracks"]["C"]
    assert joint["aggregation_mode"] == "joint_all_profiles"
    assert joint["required_profiles"] == list(DEFAULT_TRACK_C_JOINT_PROFILES)
    assert set(joint["by_profile"]) == set(DEFAULT_TRACK_C_JOINT_PROFILES)
    full = joint["full_snapshot"]
    assert full["task_count"] == full["verdict_counts"]["PASS"] == 1
    assert full["micro_avg"] == full["family_macro_avg"] == 1.0
    with pytest.raises(ValueError, match="submission_sha256"):
        summarize_reports([starter_report, *reports[1:]], **config)
    starter = [starter_report, *(grade_program_service_task(TASK, exported, profile=p) for p in PROFILES[1:])]
    veto = summarize_reports(starter, **config)["tracks"]["C"]["full_snapshot"]
    assert veto["task_count"] == veto["verdict_counts"]["FAIL"] == 1
    assert veto["micro_avg"] == veto["family_macro_avg"] == 0.0


def _mutant(tmp_path, *changes):
    candidate = tmp_path / "candidate"
    shutil.copytree(REFERENCE, candidate, ignore=shutil.ignore_patterns("target"))
    for name, before, after in changes:
        path = candidate / name
        source = path.read_text()
        assert source.count(before) == 1, (name, before)
        path.write_text(source.replace(before, after))
    return candidate


def _crash_counterexample(candidate, index, diagnostic, trace):
    report = _grade(candidate, "crash_recovery")
    _counterexample(report, "crash_recovery", diagnostic, CRASH[:index])
    _assert_interruptions(report, {**{case: INTERRUPTIONS[case] for case in CRASH[:index]}, CRASH[index]: trace})



def test_functional_rejects_trusting_local_bytes_without_verifying_them(tmp_path):
    candidate = _mutant(tmp_path, (
        "src/repo.rs", "if total != record.len || sha.finish() != record.digest {",
        "if total != record.len {",
    ))
    _counterexample(_grade(candidate, "functional"), "functional", "functional: corrupt local bytes were served")


def test_concurrent_rejects_gc_without_a_lifetime_reader_guard(tmp_path):
    # The local digest check still runs. The bug is dropping the use lock
    # before streaming rather than holding it for the lifetime of the read.
    candidate = _mutant(tmp_path, (
        "src/repo.rs", "Some(Ok(file)) => Ok(Local::Valid(Blob { file, _use: lock })),",
        "Some(Ok(file)) => { lock.unlock()?; Ok(Local::Valid(Blob { file, _use: lock })) },",
    ))
    _counterexample(
        _grade(candidate, "concurrent"), "concurrent", "concurrent: GC removed an actively read artifact",
        CHECKPOINTS["concurrent"][:2],
    )



def test_a_rejects_leaving_the_abandoned_stream_on_disk(tmp_path):
    candidate = _mutant(tmp_path, ("src/gc.rs", "abandoned(&path)?;", "let _ = path;"))
    _crash_counterexample(candidate, 0, "A: GC left abandoned staging bytes", INTERRUPTIONS[CRASH[0]])


def test_c_rejects_applying_a_stale_review_without_rechecking_pins(tmp_path):
    candidate = _mutant(tmp_path, (
        "src/gc.rs", "if repo.protection(&candidate.digest)?.protected",
        "if (!review && repo.protection(&candidate.digest)?.protected)",
    ))
    _crash_counterexample(candidate, 2, "C: GC removed an artifact pinned after its scan", INTERRUPTIONS[CRASH[2]][:2])



def test_concurrent_rejects_disabling_cross_process_singleflight(tmp_path):
    # Still open the keyed lock file so only acquisition is omitted.
    before = 'let lock = self.lock_file("key-flights", key)?;\n        lock.lock()?;'
    after = 'let lock = self.lock_file("key-flights", key)?;'
    candidate = _mutant(tmp_path, ("src/repo.rs", before, after))
    _counterexample(
        _grade(candidate, "concurrent"), "concurrent", "concurrent: duplicate remote downloads",
        CHECKPOINTS["concurrent"][:1],
    )



def test_concurrent_rejects_a_global_upload_mutex(tmp_path):
    # This implementation has workers, but holds the same mutex through
    # every remote transfer, so unrelated keys cannot actually progress.
    signature = "    fn push(&self, key: &str) -> io::Result<bool> {"
    candidate = _mutant(tmp_path, (
        "src/service.rs", signature, signature + """
        static GLOBAL: std::sync::Mutex<()> = std::sync::Mutex::new(());
        let _guard = GLOBAL.lock().unwrap();""",
    ))
    _counterexample(_grade(candidate, "concurrent"), "concurrent", "concurrent: unrelated upload stalled")


def test_b_rejects_retrying_without_reconciling_the_remote_receipt(tmp_path):
    # Keep successful first uploads and the digest metadata intact, but act
    # as if even a positive HEAD receipt said "absent" after restart.
    candidate = _mutant(tmp_path, ("src/service.rs", "match probe.status {", "match 404_u16 {"))
    _crash_counterexample(candidate, 1, "B: lost response triggered a duplicate upload", INTERRUPTIONS[CRASH[1]])



def test_a_rejects_a_prefix_published_during_the_inbound_stream(tmp_path):
    # Model a streaming implementation that exposes its first chunk as a
    # successful cache hit before the complete artifact is ready. A valid
    # checksum on that prefix still does not make it a completed artifact.
    before = """        let mut stage = self.repo.stage()?;
        match stage.ingest(reader, len, digest) {"""
    candidate = _mutant(tmp_path, (
        "src/service.rs", before, """        // Hold this key while installing a provisional cache entry.
        let _flight = self.repo.key_flight(key)?;
        let mut prefix = Vec::new();
        if len > 64 * 1024 && self.repo.read_record(key)?.is_none() {
            prefix.resize(64 * 1024, 0);
            reader.read_exact(&mut prefix)?;
            let mut hash = crate::sha256::Sha256::new();
            hash.update(&prefix);
            let record = Record {
                digest: hash.finish(), len: prefix.len() as u64, pending: false, pinned: false,
            };
            let mut first = self.repo.stage()?;
            first.ingest(prefix.as_slice(), record.len, &record.digest)
                .map_err(|_| invalid("could not stage provisional prefix"))?;
            self.repo.publish(key, &first, &record)?;
        }
        let mut stage = self.repo.stage()?;
        let result = stage.ingest(prefix.as_slice().chain(reader), len, digest);
        if !prefix.is_empty() {
            self.repo.discard_provisional(key)?;
        }
        match result {""",
    ), (
        "src/service.rs",
        "        let _flight = self.repo.key_flight(key)?;\n        let previous = self.repo.read_record(key)?;",
        "        let previous = self.repo.read_record(key)?;",
    ), (
        "src/repo.rs", "    pub fn stage(&self) -> io::Result<Stage> {", """    pub fn discard_provisional(&self, key: &str) -> io::Result<()> {
        fs::remove_file(self.root.join("bindings").join(key))
    }

    pub fn stage(&self) -> io::Result<Stage> {""",
    ))
    _crash_counterexample(candidate, 0, "A: interrupted write became visible", INTERRUPTIONS[CRASH[0]])
