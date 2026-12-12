"""Repository contracts checked by the CI pytest shards."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from slb.cli import build_parser
from slb.profile import build_capability_profile, observe_track_a2_p2p, observe_track_b_safety_gate
from slb.snapshot import load_snapshot

REPO_ROOT = Path(__file__).resolve().parents[1]
SNAPSHOTS_DIR = REPO_ROOT / "examples/snapshots"

# Canonical SHA-256 digests of all frozen release public snapshots (never mutate).
PINNED_PUBLIC_SNAPSHOT_SHAS = {
    "v2026.12.0.public.json": "06d49e0c6acc34a12f7b4218a6ce299457f869acc6b8f3293df78cc786a74e06",
    "v2026.12.1.public.json": "0abd58ce7640e9f0d09f0acf95d887c45b0ff76f97aee098902a0c212278ed1a",
    "v2027.01.0.public.json": "7846c7585adff28a9879e45a75ecdf479cdf0648a3fa503411e94e56b97263d1",
    "v2027.01.0_delta.public.json": "3fccb284084956a7f9fb90d9fc5fcb38e13b249e7d7144b0313a9c4354e4499e",
    "v2027.02.0.public.json": "b93c270c9b24a3c070b60c38d125cdbc7bfda08e993467e6c695fc127a806c9b",
    "v2027.02.0_delta.public.json": "0c0181c4a826fe85b24c99eaa1709e49d3836c5ec4313293d9e582c4353de574",
    "v2027.03.0.public.json": "c96151120e4099ab1d5b191b2040f4e6e70ffa079d0fedce5f69724a20d9afec",
    "v2027.03.0_delta.public.json": "f82f7f6e62408eb87c402f8e8dd443f226e609ea2eaced265749afc2379e4cc9",
}

_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


def test_paired_repos_keep_refs_on_fresh_checkout() -> None:
    # Git requires refs/ even with packed-refs. An empty local directory hides
    # this packaging error until a fresh checkout, so check the index as well.
    tracked = None
    if (REPO_ROOT / ".git").exists():
        paths = subprocess.check_output(
            ["git", "ls-files", "-z", "examples/tasks_*/a*/repo_bare/refs/*"],
            cwd=REPO_ROOT,
        ).decode().split("\0")
        tracked = {path.partition("/refs/")[0] for path in paths if path}
    for task in (REPO_ROOT / "examples").glob("tasks_*/a*/task.json"):
        repo = task.parent / "repo_bare"
        relative = repo.relative_to(REPO_ROOT).as_posix()
        assert (repo / "refs").is_dir(), f"Missing refs directory in {relative}"
        if tracked is not None:
            assert relative in tracked, f"Commit a ref or refs/.gitkeep in {relative}"


def test_frozen_snapshots_digests_rolling_48_balance_and_zero_private_leaks() -> None:
    for fname, sha_prefix in PINNED_PUBLIC_SNAPSHOT_SHAS.items():
        path = SNAPSHOTS_DIR / fname
        assert path.is_file(), f"Missing frozen snapshot {fname}"
        raw = json.loads(path.read_text(encoding="utf-8"))
        snap = load_snapshot(path)
        assert snap.snapshot_sha256.startswith(sha_prefix), (
            f"{fname}: expected SHA prefix {sha_prefix}, got {snap.snapshot_sha256}"
        )
        if fname.endswith(".public.json"):
            assert raw.get("view") == "public"
            assert not any(e.is_private_anchor for e in snap.entries), f"Private anchor leaked into {fname}"
            assert not any("_priv_" in e.task_id for e in snap.entries), f"Private ID leaked into {fname}"

    # Verify Active 48 exact 16 B / 16 C / 16 A balance and retirement hygiene on v2027.02.0 and v2027.03.0
    for snap_name in ("v2027.02.0.public.json", "v2027.03.0.public.json"):
        snap_cur = load_snapshot(SNAPSHOTS_DIR / snap_name)
        active = snap_cur.active_entries(include_private_anchors=False)
        retired = [e for e in snap_cur.entries if e.retired and not e.is_private_anchor]
        by_track = {"B": set(), "C": set(), "A1": set(), "A2": set()}
        for e in active:
            by_track[e.track].add(e.task_id)
        assert len(by_track["B"]) == 16, snap_name
        assert len(by_track["C"]) == 16, snap_name
        assert len(by_track["A1"]) == 16, snap_name
        assert by_track["A1"] == by_track["A2"], f"{snap_name}: Active A1/A2 parity violated"

        ret_a1 = {e.task_id for e in retired if e.track == "A1"}
        ret_a2 = {e.task_id for e in retired if e.track == "A2"}
        assert ret_a1 == ret_a2, f"{snap_name}: Retired A1/A2 parity violated"
        for e in retired:
            assert e.retired_reason and e.retired_reason.strip(), f"{snap_name}: Retired entry {e.task_id} missing retired_reason"


def test_v23_task_admission_structural_guardrails() -> None:
    root = REPO_ROOT / "examples/tasks_v2_3"
    dirs = sorted(p for p in root.iterdir() if p.is_dir())
    assert len(dirs) == 18
    for task_dir in dirs:
        tid = task_dir.name
        if tid.startswith("b23_"):
            prompt_lines = (task_dir / "prompt.md").read_text(encoding="utf-8").splitlines()
            assert 8 <= len(prompt_lines) <= 16, f"{tid}: v2.3 Track B prompt must stay concise (8-16L), got {len(prompt_lines)}"
            refs = [p for p in task_dir.rglob("reference*") if p.is_file()]
            assert len(refs) >= 2, f"{tid}: Track B must provide >=2 heterogeneous reference implementations"
        elif tid.startswith("c23_"):
            intent_lines = (task_dir / "intent.md").read_text(encoding="utf-8").splitlines()
            assert 15 <= len(intent_lines) <= 32, f"{tid}: v2.3 Track C intent must stay concise (15-32L), got {len(intent_lines)}"
            starter_files = [p for p in (task_dir / "starter").rglob("*") if p.is_file()]
            assert len(starter_files) >= 3, f"{tid}: v2.3 Track C starter must be multi-file (>=3), got {len(starter_files)}"
        elif tid.startswith("a23_"):
            for req in ("a1_prompt.md", "a1_schema.json", "a1_scenarios.json", "a1_ground_truth.json", "a2_prompt.md", "ground_truth.patch", "test.patch"):
                assert (task_dir / req).is_file(), f"{tid}: missing paired Track A artifact {req}"
            a2_text = (task_dir / "a2_prompt.md").read_text(encoding="utf-8")
            assert len(a2_text.splitlines()) <= 25, f"{tid}: a2_prompt.md unexpectedly long"


def test_v30_task_admission_structural_guardrails() -> None:
    root = REPO_ROOT / "examples/tasks_v3_0"
    dirs = sorted(p for p in root.iterdir() if p.is_dir())
    assert len(dirs) == 12
    for task_dir in dirs:
        tid = task_dir.name
        meta = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
        assert meta["origin_date"] > "2026-10-01", f"{tid}: v3 task must be strictly post-cutoff (>2026-10-01)"
        if tid.startswith("b30_"):
            prompt_lines = (task_dir / "prompt.md").read_text(encoding="utf-8").splitlines()
            assert 8 <= len(prompt_lines) <= 16, f"{tid}: v3 Track B prompt must stay concise (8-16L), got {len(prompt_lines)}"
            refs = [p for p in task_dir.rglob("reference*") if p.is_file()]
            assert len(refs) >= 2, f"{tid}: Track B must provide >=2 heterogeneous reference implementations"
        elif tid.startswith("c30_"):
            intent_lines = (task_dir / "intent.md").read_text(encoding="utf-8").splitlines()
            assert 15 <= len(intent_lines) <= 32, f"{tid}: v3 Track C intent must stay concise (15-32L), got {len(intent_lines)}"
            starter_files = [p for p in (task_dir / "starter").rglob("*") if p.is_file()]
            assert len(starter_files) >= 3, f"{tid}: v3 Track C starter must be multi-file (>=3), got {len(starter_files)}"
            assert (task_dir / "reference_a").is_dir() and (task_dir / "reference_b").is_dir(), (
                f"{tid}: v3 Track C must provide dual heterogeneous reference_a/ and reference_b/ directories"
            )
        elif tid.startswith("a30_"):
            assert meta["a1"]["mode"] == "exec_repro", f"{tid}: v3 Track A must use a1.mode == 'exec_repro'"
            for req in ("a1_prompt.md", "a1_schema.json", "a1_scenarios.json", "a1_ground_truth.json", "a1_runner.py", "a2_prompt.md", "ground_truth.patch", "test.patch"):
                assert (task_dir / req).is_file(), f"{tid}: missing paired Track A artifact {req}"
            assert (task_dir / meta["a1"]["reference_repro_path"]).is_file(), f"{tid}: missing reference reproducer"
            a2_text = (task_dir / "a2_prompt.md").read_text(encoding="utf-8")
            assert len(a2_text.splitlines()) <= 25, f"{tid}: a2_prompt.md unexpectedly long"
        else:
            raise AssertionError(f"Unexpected v3 task directory prefix: {tid}")


def test_instruction_inventory(monkeypatch) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    from audit_agent_text import inventory, kind

    for path in ("AGENTS.override.md", "sub/AGENTS.md", ".cursor/rules/a.mdc",
                 ".cursorrules", ".github/copilot-instructions.md", ".claude/rules/team.md"):
        assert kind(Path(path)) == "instruction"
    assert kind(Path(".agents/skills/check/SKILL.md")) == "skill"
    assert kind(Path("examples/tasks_v3_1/example/intent.md")) == "task"
    if (REPO_ROOT / ".git").exists():
        instructions = [name for group, _, name in inventory(REPO_ROOT) if group in {"skill", "instruction"}]
        assert instructions == ["AGENTS.md"], "Review new implicit context against the minimal baseline"
    assert 0 < (REPO_ROOT / "AGENTS.md").stat().st_size <= 640


def test_docs_links_and_root_hygiene() -> None:
    # No stray non-project root images or backup files
    assert not (REPO_ROOT / "pelican-on-a-bike.svg").exists()
    for p in REPO_ROOT.iterdir():
        assert not p.name.endswith((".bak", ".orig")), f"Stray backup file in repo root: {p.name}"

    active_docs = [REPO_ROOT / "AGENTS.md", REPO_ROOT / "README.md",
                   *(REPO_ROOT / "docs").rglob("*.md")]
    for doc in active_docs:
        assert doc.is_file(), f"Missing active doc {doc}"
        text = doc.read_text(encoding="utf-8")
        for match in _MD_LINK_RE.finditer(text):
            target = match.group(1).strip()
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            rel_path = target.split("#", 1)[0]
            if not rel_path:
                continue
            resolved = (doc.parent / rel_path).resolve()
            assert resolved.exists(), f"Broken markdown link {target!r} in {doc.relative_to(REPO_ROOT)}"


def test_readme_cli_subcommands_are_valid() -> None:
    parser = build_parser()
    subparsers_action = next(a for a in parser._actions if getattr(a, "choices", None) and isinstance(a.choices, dict))
    valid_cmds = set(subparsers_action.choices.keys())
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for m in re.finditer(r"\bslb\s+([a-z][a-z0-9-]*)", readme):
        cmd = m.group(1)
        if cmd in ("--help",):
            continue
        assert cmd in valid_cmds, f"README.md references unknown CLI subcommand `slb {cmd}`"


def test_profile_strict_cutoff_and_observed_only_reliability(tmp_path: Path) -> None:
    rep = tmp_path / "reports"
    for sub in ("B", "A1", "A2"):
        (rep / sub).mkdir(parents=True)

    # Boundary date == cutoff must be pre_cutoff (strict '>' parity with scoring.py)
    (rep / "B/b23_go_ok.json").write_text(json.dumps({
        "task_id": "b23_go_ok", "track": "B", "quadrant": "system_tools_lang",
        "origin_date": "2026-10-01", "verdict": "PASS",
        "stats": {"gates": {"gate1_safety": {"passed": True, "checks_run": 3}}},
    }))
    # Unexecuted B safety gate (checks_run=0) must NOT dilute safety denominator
    (rep / "B/b23_rs_build.json").write_text(json.dumps({
        "task_id": "b23_rs_build", "track": "B", "quadrant": "system_tools_lang",
        "origin_date": "2026-10-02", "verdict": "INVALID", "error_kind": "BUILD_FAILED",
        "stats": {"gates": {"gate1_safety": {"passed": False, "checks_run": 0}}},
    }))
    # A2 stopped at F2P (P2P(0/0)) must NOT count as passed P2P
    (rep / "A1/a23_oss_nats.json").write_text(json.dumps({
        "task_id": "a23_oss_nats", "track": "A1", "quadrant": "system_tools_lang",
        "origin_date": "2026-10-02", "verdict": "PASS",
    }))
    (rep / "A2/a23_oss_nats.json").write_text(json.dumps({
        "task_id": "a23_oss_nats", "track": "A2", "quadrant": "system_tools_lang",
        "origin_date": "2026-10-02", "verdict": "FAIL", "error_kind": "A2_F2P_FAIL",
        "coverage": ["A2_F2P(0/3)", "A2_P2P(0/0)"],
    }))

    assert observe_track_b_safety_gate({"stats": {"gates": {"gate1_safety": {"passed": False, "checks_run": 0}}}}) is None
    assert observe_track_a2_p2p({"verdict": "FAIL", "error_kind": "A2_F2P_FAIL", "coverage": ["A2_P2P(0/0)"]}) is None

    prof = build_capability_profile([tmp_path], knowledge_cutoff="2026-10-01")
    cr = prof["capability_profile"]["code_reliability"]
    assert cr["safety_gate_observed_passed"] == 1
    assert cr["safety_gate_observed_total"] == 1
    assert cr["safety_gate_unobserved_count"] == 1
    assert cr["safety_gate_integrity_pct"] == 100.0
    assert cr["p2p_suites_total"] == 0
    assert cr["p2p_unobserved_count"] == 1
    assert cr["p2p_zero_regression_pct"] is None
    assert prof["sub_leaderboards"]["by_cutoff"]["pre_cutoff"]["total"] == 1
    assert prof["sub_leaderboards"]["by_cutoff"]["post_cutoff"]["total"] == 2


def test_harness_provider_and_model_policy_mechanically_enforced(tmp_path: Path) -> None:
    import subprocess
    import sys

    dsh_script = REPO_ROOT / "examples/harnesses/dsh_contestant.py"
    r_bailian = subprocess.run(
        [
            sys.executable, str(dsh_script),
            "--export-dir", str(tmp_path), "--output", str(tmp_path / "out.json"),
            "--track", "B", "--provider", "bailian",
        ],
        capture_output=True, text=True,
    )
    assert r_bailian.returncode == 2 and "bailian" in r_bailian.stderr.lower()

    r_ds = subprocess.run(
        [
            sys.executable, str(dsh_script),
            "--export-dir", str(tmp_path), "--output", str(tmp_path / "out.json"),
            "--track", "B", "--provider", "bailian-token-plan", "--model", "deepseek-v4-pro-0813",
        ],
        capture_output=True, text=True,
    )
    assert r_ds.returncode == 2 and "deepseek-v4-pro-0813" in r_ds.stderr

    codex_src = (REPO_ROOT / "examples/harnesses/codex_contestant.py").read_text(encoding="utf-8")
    assert "--ignore-user-config" in codex_src and "--ignore-rules" in codex_src

    claude_script = REPO_ROOT / "examples/harnesses/claude_contestant.py"
    claude_src = claude_script.read_text(encoding="utf-8")
    assert "--bare" in claude_src and "--disable-slash-commands" in claude_src and "--no-session-persistence" in claude_src
    r_claude_nomodel = subprocess.run(
        [
            sys.executable, str(claude_script),
            "--export-dir", str(tmp_path), "--output", str(tmp_path / "out.json"),
            "--track", "B",
        ],
        capture_output=True, text=True,
    )
    assert r_claude_nomodel.returncode == 2 and "--model" in r_claude_nomodel.stderr


def test_public_task_metadata_matches_analytics_and_web() -> None:
    from slb.profile import _infer_language
    from slb.stats import _infer_wave

    bank = json.loads((REPO_ROOT / "web/src/data/tasks.json").read_text(encoding="utf-8"))
    snapshot = load_snapshot(SNAPSHOTS_DIR / "v2027.03.0.public.json")
    assert bank["snapshot_sha256"] == snapshot.snapshot_sha256
    assert bank["snapshot_entries"] == len(snapshot.entries)
    assert len(bank["tasks"]) == bank["total_tasks"] == len({e.task_id for e in snapshot.entries})
    catalog = {task["task_id"]: task for task in bank["tasks"]}
    assert set(catalog) == {e.task_id for e in snapshot.entries}
    for tid, task in catalog.items():
        version = _infer_wave(tid).replace(".", "_")
        path = REPO_ROOT / "examples" / f"tasks_{version}" / tid / "task.json"
        meta = json.loads(path.read_text(encoding="utf-8"))
        language = meta.get("language", "python")
        assert task["language"] == language, tid
        assert _infer_language(tid) == ("typescript" if language == "javascript" else language), tid
        assert task["verification_mode"] == meta["task_format"], tid
