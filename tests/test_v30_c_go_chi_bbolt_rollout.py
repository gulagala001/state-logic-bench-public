"""Offline Track C certification of the deployment rollout orchestrator."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from slb.program_services import get_program_service
from slb.v2.track_c_program import ProgramServiceTaskBundle, grade_program_service_task

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v3_0/c30_go_chi_bbolt_deploy_rollout_orchestrator"
STARTER = TASK / "starter"
REFERENCES = ("reference_a", "reference_b")
SPEC = "v3_go_chi_bbolt_rollout"
PROFILES = ("functional", "concurrent", "crash_recovery")
PUBLIC = {
    "task_format": "v2_cli_daemon",
    "track": "C",
    "task_id": TASK.name,
    "language": "go",
    "origin_date": "2026-12-09",
    "family": "deploy_rollout_orchestrator",
    "tier": 3,
    "quadrant": "distributed_physical_control",
    "required_profiles": list(PROFILES),
    "spec_file": "intent.md",
}
STARTER_ROOT = {"api.go", "cluster.go", "go.mod", "go.sum", "main.go", "store.go", "vendor"}
REQUIRED_IMPORTS = ("github.com/go-chi/chi/v5", "go.etcd.io/bbolt")
MAX_IN_FLIGHT = 8
CHECKPOINTS = {
    "functional": ("staged_promotion", "abort_and_baseline"),
    "concurrent": ("exclusive_service", "abort_promote_race", "abort_inflight"),
    "crash_recovery": ("lost_reply", "lost_reply_before_commit", "durable_outage", "paused_transitions"),
}
COVERAGE = {
    "functional": "SAMPLED(2)",
    "concurrent": f"CONCURRENT_SAMPLED(3,max_in_flight={MAX_IN_FLIGHT})",
    "crash_recovery": "CRASH_RECOVERY(4/4)",
}
REPLAY_FAILURE = "abort_and_baseline: admitted a competing rollout after terminal replay"
EXCLUSIVE_FAILURE = "exclusive_service: more than one active rollout was acknowledged"


def _slb(*args):
    cmd = [str(Path(sys.executable).with_name("slb")), *map(str, args)]
    run = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, f"{run.args}\nstdout: {run.stdout}\nstderr: {run.stderr}"
    return json.loads(run.stdout)


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    out = tmp_path_factory.mktemp("rollout-public")
    dest = out / TASK.name
    assert _slb("export", "--task", TASK, "--track", "C", "--out", out) == {
        **PUBLIC, "export_dir": str(dest.resolve()),
    }
    assert {p.name for p in out.iterdir()} == {TASK.name}
    assert dest.is_dir() and not dest.is_symlink()
    return dest


def _entries(root):
    return {p.relative_to(root).as_posix(): p for p in root.rglob("*")}


def _assert_same_entries(expected, actual):
    assert set(actual) == set(expected)
    for name, source in expected.items():
        copy = actual[name]
        assert not source.is_symlink() and not copy.is_symlink(), name
        if source.is_dir():
            assert copy.is_dir(), name
        else:
            assert source.is_file() and copy.is_file(), name
            assert copy.read_bytes() == source.read_bytes(), name


def test_registry_and_export_are_public_only(exported):
    bundle = ProgramServiceTaskBundle.load(TASK)
    assert bundle.program_service_spec == SPEC and not bundle.private_anchor
    assert bundle.max_wall_seconds == 90.0
    assert bundle.public_metadata() == PUBLIC
    spec = get_program_service(SPEC)
    assert spec.crash_scenarios == CHECKPOINTS["crash_recovery"]
    assert spec.max_in_flight == MAX_IN_FLIGHT

    starter = _entries(STARTER)
    assert {p.name for p in STARTER.iterdir()} == STARTER_ROOT
    assert starter["vendor/modules.txt"].is_file()
    for package in REQUIRED_IMPORTS:
        assert starter[f"vendor/{package}"].is_dir()

    entries = _entries(exported)
    public = entries.pop("task_public.json")
    assert public.is_file() and not public.is_symlink()
    assert json.loads(public.read_bytes()) == PUBLIC
    _assert_same_entries({**starter, "intent.md": TASK / "intent.md"}, entries)
    assert 18 <= len(entries["intent.md"].read_text().splitlines()) <= 28

    hidden = {name for names in CHECKPOINTS.values() for name in names} | {
        "program_service_spec", "max_wall_seconds", "private_anchor", SPEC,
    }
    hidden_bytes = tuple(token.encode() for token in hidden)
    for path in (*entries.values(), public):
        relative = path.relative_to(exported)
        assert not set(relative.parts) & {"task.json", "sources.md", *REFERENCES, f"{SPEC}.py"}, relative
        if path.is_file():
            raw = path.read_bytes()
            assert not any(token in raw for token in hidden_bytes), relative


def _go(candidate, env, *args):
    run = subprocess.run(["go", *args], cwd=candidate, env=env, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, f"{run.args} in {candidate}\nstdout: {run.stdout}\nstderr: {run.stderr}"
    return run.stdout


@pytest.mark.parametrize("implementation", ("exported", *REFERENCES))
def test_go_build_uses_only_the_checked_in_dependencies(exported, implementation, tmp_path):
    candidate = exported if implementation == "exported" else TASK / implementation
    for name in ("go.mod", "go.sum"):
        source = candidate / name
        assert source.is_file() and not source.is_symlink()
        assert source.read_bytes() == (STARTER / name).read_bytes(), name
    assert (candidate / "vendor").is_dir() and not (candidate / "vendor").is_symlink()
    _assert_same_entries(_entries(STARTER / "vendor"), _entries(candidate / "vendor"))
    mod = (candidate / "go.mod").read_text().splitlines()
    assert [line for line in mod if line.startswith("go ")] in (["go 1.23"], ["go 1.23.0"])
    assert not any(line.startswith(("toolchain ", "replace ")) for line in mod)

    modcache = tmp_path / "empty-modcache"
    modcache.mkdir()
    env = {
        **os.environ, "GOENV": "off", "GOFLAGS": "", "GOWORK": "off", "GO111MODULE": "on",
        "GOTOOLCHAIN": "local", "GOPROXY": "off", "GOSUMDB": "off", "GONOPROXY": "none",
        "CGO_ENABLED": "0", "GOMODCACHE": str(modcache),
    }
    # The same default vendor selection used by the grader must work without a cache.
    layout = "{{if and (not .Standard) (not .Module.Main)}}{{.ImportPath}}|{{.Module.Path}}|{{.Dir}}{{end}}"
    listed = _go(candidate, env, "list", "-deps", "-f", layout, ".")
    deps = [line.split("|", 2) for line in listed.splitlines() if line]
    assert set(REQUIRED_IMPORTS) <= {package for package, _, _ in deps}
    assert {module for _, module, _ in deps} == {*REQUIRED_IMPORTS, "golang.org/x/sys"}
    for package, _, directory in deps:
        assert Path(directory) == candidate / "vendor" / package, (package, directory)
    binary = tmp_path / "rollout"
    _go(candidate, env, "build", "-o", str(binary), ".")
    assert binary.is_file() and os.access(binary, os.X_OK)
    assert not any(modcache.iterdir())


def _assert_report(report, profile, expected="PASS"):
    assert report["task_id"] == TASK.name and report["task_format"] == "v2_cli_daemon", report
    assert report["program_profile"] == profile, report
    assert report["profile"] == ("sequential" if profile == "functional" else profile), report
    assert report["isolation_mode"] == "trusted_local_subprocess", report
    assert report["official_eligible"] is False, report
    assert (report["verdict"], report["score"], report["termination_reason"]) == (
        ("PASS", 1, "COMPLETED") if expected == "PASS" else ("FAIL", 0, "COUNTEREXAMPLE_FOUND")
    ), report
    assert not report["details"].get("cleanup_errors"), report


def _assert_pass(report, profile):
    _assert_report(report, profile)
    assert report["coverage"] == [COVERAGE[profile]], report
    assert report["details"]["checkpoints"] == list(CHECKPOINTS[profile]), report


def _counterexample(report, profile, diagnostic, checkpoints=()):
    _assert_report(report, profile, "FAIL")
    assert diagnostic in report["error"], report
    assert report["details"]["checkpoints"] == list(checkpoints), report
    coverage = [f"CRASH_RECOVERY({len(checkpoints)}/{len(CHECKPOINTS[profile])})"] if profile == "crash_recovery" else []
    assert report["coverage"] == coverage, report


@pytest.mark.parametrize("implementation", REFERENCES)
@pytest.mark.parametrize("profile", PROFILES)
def test_reference_passes_profile(implementation, profile):
    _assert_pass(grade_program_service_task(TASK, TASK / implementation, profile=profile), profile)


def test_exported_starter_admits_a_competing_rollout(exported):
    report = grade_program_service_task(TASK, exported, profile="functional")
    _counterexample(report, "functional", REPLAY_FAILURE, CHECKPOINTS["functional"][:1])


@pytest.mark.parametrize(("profile", "diagnostic"), (
    ("concurrent", EXCLUSIVE_FAILURE),
    ("crash_recovery", "lost_reply:"),
))
def test_exported_starter_fails_stronger_profiles_cleanly(exported, profile, diagnostic):
    report = grade_program_service_task(TASK, exported, profile=profile)
    _counterexample(report, profile, diagnostic)
    if profile == "crash_recovery":
        lost, = [row for row in report["details"]["audit"]["lost_reply"] if row.get("result") == "reply_lost"]
        assert lost["change"]["percent"] == 50
        assert "authoritative cluster read" in report["error"], report


def _mutate(path, reference, *changes):
    candidate = path / "candidate"
    shutil.copytree(TASK / reference, candidate)
    for name, original, replacement in changes:
        source = candidate / name
        text = source.read_text()
        assert text.count(original) == 1, (name, original)
        source.write_text(text.replace(original, replacement))
    return candidate


def test_terminal_replay_is_not_a_competing_rollout(tmp_path):
    # Checking current ownership before looking up the original receipt
    # rejects a delayed retry as soon as a successor takes the service.
    candidate = _mutate(tmp_path, "reference_a", (
        "state.go", "previous, err := readRollout(tx, spec.ID)",
        """if who := tx.Bucket(ownersBucket).Get(dbKey(spec.Service)); who != nil && string(who) != spec.ID {
            return errServiceOwned
        }
        previous, err := readRollout(tx, spec.ID)""",
    ))
    report = grade_program_service_task(TASK, candidate, profile="functional")
    _counterexample(report, "functional", "abort_and_baseline: create second-", CHECKPOINTS["functional"][:1])
    assert "HTTP 409" in report["error"]


def test_terminal_replay_cannot_release_the_successors_reservation(tmp_path):
    candidate = _mutate(tmp_path, "reference_a", (
        "state.go", "r = previous",
        """r = previous
            if r.terminal() {
                return tx.Bucket(ownersBucket).Delete(dbKey(spec.Service))
            }""",
    ))
    report = grade_program_service_task(TASK, candidate, profile="functional")
    _counterexample(report, "functional", REPLAY_FAILURE, CHECKPOINTS["functional"][:1])


def test_concurrent_rejects_accepting_two_rollout_ids_for_one_service(tmp_path):
    # Keep the durable journal and idempotent retries, but allow a different ID
    # to overwrite a service's reservation in the admission transaction.
    candidate = _mutate(tmp_path, "reference_b", (
        "journal.go",
        "\t\tif owner.Get(key) != nil {\n\t\t\treturn errOwned\n\t\t}\n",
        "",
    ))
    report = grade_program_service_task(TASK, candidate, profile="concurrent")
    _counterexample(report, "concurrent", EXCLUSIVE_FAILURE)


def test_crash_recovery_rejects_physical_repost_of_a_committed_stage(tmp_path):
    # The cluster dedupes the exact key/effect, so checking only final state
    # would accept this needless POST after an authoritative matching read.
    candidate = _mutate(tmp_path, "reference_a", (
        "orchestrator.go",
        "case latest == change.Effect:\n\t\treturn o.confirm(r)",
        "case latest == change.Effect:\n\t\t_, _ = o.cluster.apply(ctx, change.Effect)\n\t\treturn o.confirm(r)",
    ))
    report = grade_program_service_task(TASK, candidate, profile="crash_recovery")
    _counterexample(report, "crash_recovery", "lost_reply: unexpected cluster applies")
    ledger = report["details"]["audit"]["lost_reply"]
    lost, = [i for i, row in enumerate(ledger) if row.get("result") == "reply_lost"]
    replay, = [i for i, row in enumerate(ledger) if row.get("result") == "duplicate"]
    assert ledger[replay]["change"] == ledger[lost]["change"], ledger
    change = ledger[lost]["change"]
    assert any(row["kind"] == "read" and row["service"] == change["service"] and
               row["status"] == 200 and row["revision"] == change["revision"]
               for row in ledger[lost + 1:replay]), ledger


def test_concurrent_rejects_refusing_abort_during_nonfinal_apply(tmp_path):
    candidate = _mutate(tmp_path, "reference_b", (
        "journal.go",
        "if i.Percent == 100 && r.Uncertain {",
        "if i.Percent > 0 && r.Uncertain {",
    ))
    report = grade_program_service_task(TASK, candidate, profile="concurrent")
    _counterexample(report, "concurrent", "abort_inflight: abort for", CHECKPOINTS["concurrent"][:2])
    rows = report["details"]["audit"]["abort_inflight"]
    held, = [i for i, row in enumerate(rows) if row["kind"] == "held"]
    other, = [i for i, row in enumerate(rows) if row.get("result") == "committed" and row["change"]["percent"] == 24]
    assert held < other, rows
    assert not any(row.get("result") == "committed" and row["change"]["percent"] == 0 for row in rows), rows
