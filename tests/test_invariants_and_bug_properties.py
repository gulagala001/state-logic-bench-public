"""Property oracles for snapshot identity, grading, aggregation and cache admission.

Only public fixtures and disposable local files are used; no contestant, Docker
engine or model is needed to exercise these contracts.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from copy import deepcopy
from dataclasses import replace
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from hypothesis import example, given, settings, strategies as st

from slb import runner, scoring
from slb.sandbox import SandboxConfig
from slb.snapshot import (
    SnapshotEntry, _hash_task_dir, build_snapshot, build_snapshot_from_tasks_dir,
    create_snapshot_revision, load_snapshot,
)
from slb.v2 import track_b_kernel
from slb.v2.track_a_paired import _identifier_matches_alias, export_paired_a_task, grade_paired_a1
from slb.v2.track_c_http import export_http_service_task
from slb.v2.track_c_program import ProgramServiceContext, _evaluate_profile, export_program_service_task

# Snapshot properties (#1–4, f0506a26 and 6f35df43). All writes go to per-example temporary directories.


_snap_date = "2026-11-26"
_snap_sha = st.binary(min_size=32, max_size=32).map(bytes.hex)
_snap_tracks = st.sampled_from(("A1", "A2", "B", "C"))


def _snap_hash(obj):
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _snap_entry(task_id, track, sha, **kwargs):
    return SnapshotEntry(task_id, track, "family_" + task_id, 2, "tools", _snap_date, sha, **kwargs)


def _snap_build(entries, **extra):
    return build_snapshot(snapshot_version="test-v1", created_date=_snap_date, entries=entries, **extra)


@settings(deadline=None, max_examples=24)
@given(keys=st.lists(st.tuples(_snap_tracks, st.integers(0, 12)), min_size=2,
                     max_size=9, unique=True), data=st.data())
def test_snapshot_permutations_and_duplicate_keys(keys, data):
    entries = [_snap_entry(f"task-{i}", track, data.draw(_snap_sha)) for track, i in keys]
    expected = _snap_build(entries)
    permuted = _snap_build(data.draw(st.permutations(entries)))
    assert expected.to_dict() == permuted.to_dict()
    assert expected.snapshot_sha256 == permuted.snapshot_sha256
    assert [(e.track, e.task_id) for e in permuted.entries] == sorted((e.track, e.task_id) for e in entries)
    # Equal key, unequal content is still a duplicate.
    duplicate = replace(data.draw(st.sampled_from(entries)), tier=3)
    with pytest.raises(ValueError, match="Duplicate"):
        _snap_build([duplicate, *entries])


@settings(deadline=None, max_examples=18)
@given(files=st.dictionaries(
    st.tuples(st.sampled_from(("data", "src/nested", "__pycache__like")),
              st.text(alphabet="abcd1234", min_size=1, max_size=8)).map(lambda t: "/".join(t)),
    st.binary(max_size=40), min_size=1, max_size=7),
    noise=st.one_of(st.none(), st.binary(max_size=32)), data=st.data())
def test_snapshot_task_inventory_independent_oracle(files, noise, data):
    inventory = {"task.json": b'{"track":"B"}', **files}
    order = data.draw(st.permutations(sorted(inventory)))
    victim = data.draw(st.sampled_from(sorted(files)))

    def digest(file_map):
        return _snap_hash({"format": "slb.task_inventory/0.1", "files": [
            {"path": path, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
            for path, content in sorted(file_map.items())
        ]})

    with TemporaryDirectory() as tmp:
        # A cache-like *ancestor* is not part of any relative inventory path.
        left, right = Path(tmp) / "__pycache__" / "left", Path(tmp) / "right"
        for root, paths in ((left, order), (right, reversed(order))):
            for path in paths:
                dest = root / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(inventory[path])
        if noise is not None:
            for cache in ("__pycache__", ".git", ".pytest_cache"):
                cached = right / "src" / cache / "ignored"
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_bytes(noise)
        before = digest(inventory)
        assert _hash_task_dir(left) == _hash_task_dir(right) == before
        (right / victim).write_bytes(inventory[victim] + b"!")
        after = _hash_task_dir(right)
        assert after == digest({**inventory, victim: inventory[victim] + b"!"})
        assert after != before


@pytest.mark.parametrize("visibility", ["public", "mixed", "private"])
@settings(deadline=None, max_examples=12)
@given(ids=st.lists(st.integers(0, 9999), unique=True, min_size=2, max_size=6), data=st.data())
def test_snapshot_public_commitment_and_privacy(visibility, ids, data):
    entries = [_snap_entry(f"public_{i}_end", data.draw(_snap_tracks), data.draw(_snap_sha),
                           retired=data.draw(st.booleans())) for i in ids]
    private = []
    if visibility == "private":
        entries = []  # A nonempty admin roster can have an empty public projection.
    if visibility != "public":
        # Include both active and historical private IDs, and a multi-track ID.
        for index, i in enumerate(ids):
            private.append(_snap_entry(f"secret_{i}_end", "A1", data.draw(_snap_sha),
                                       is_private_anchor=True, retired=index % 2 == 1))
        private.append(replace(private[0], track="A2"))
    notes = "admin review: " + ",".join(e.task_id for e in private)
    admin = _snap_build(entries + private, revision_notes=notes)
    manifest = admin.public_view()
    wire = json.dumps(manifest)
    assert {e["task_id"] for e in manifest["entries"]} == {e.task_id for e in entries}
    assert manifest["private_anchor_count"] == len(private)
    assert manifest["revision_notes"] == ("" if private else notes)
    assert all(e.task_id not in wire for e in private)
    assert manifest["snapshot_sha256"] == admin.snapshot_sha256
    payload_keys = ("snapshot_version", "created_date", "parent_version", "parent_snapshot_sha256",
                    "revision_notes", "entries")
    projection_sha = _snap_hash({k: manifest[k] for k in payload_keys})
    public_commitment = _snap_hash({
        "view": "public",
        **{k: manifest[k] for k in payload_keys},
        "private_anchor_count": len(private),
        "snapshot_sha256": admin.snapshot_sha256,
    })
    assert manifest["public_snapshot_sha256"] == public_commitment
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "manifest.json"
        path.write_text(wire, encoding="utf-8")
        loaded = load_snapshot(path)
        assert loaded.snapshot_sha256 == projection_sha
        assert loaded.entries == tuple(e for e in admin.entries if not e.is_private_anchor)
        # Double round-trip preserves hidden anchor provenance and commitment even for all-private views.
        re_exported = loaded.public_view()
        assert re_exported["private_anchor_count"] == len(private)
        assert re_exported["snapshot_sha256"] == admin.snapshot_sha256
        assert re_exported["public_snapshot_sha256"] == public_commitment
        path.write_text(json.dumps(re_exported), encoding="utf-8")
        assert load_snapshot(path).snapshot_sha256 == projection_sha
        # Stripping public_snapshot_sha256 from ANY newly built manifest (including public-only!) MUST fail.
        unsigned = json.loads(wire)
        unsigned.pop("public_snapshot_sha256", None)
        path.write_text(json.dumps(unsigned), encoding="utf-8")
        with pytest.raises(ValueError, match="integrity"):
            load_snapshot(path)
        # Altering private_anchor_count alone while keeping both digests untouched MUST fail.
        spoofed_count = json.loads(wire)
        spoofed_count["private_anchor_count"] = len(private) + 1
        path.write_text(json.dumps(spoofed_count), encoding="utf-8")
        with pytest.raises(ValueError, match="integrity"):
            load_snapshot(path)
        if private:
            # Stripped public projections with hidden anchors must refuse BOTH admin serialization and revision.
            with pytest.raises(ValueError, match="admin_full"):
                loaded.to_dict()
            with pytest.raises(ValueError, match="hidden private anchors"):
                create_snapshot_revision(
                    loaded, revised_version="test-v2", created_date=_snap_date,
                    updated_entries=[replace(entries[0], tier=3)] if entries else [],
                    revision_notes="cannot revise stripped public projection",
                )
        for i in range(len(entries)):
            tampered = json.loads(wire)
            e = tampered["entries"][i]
            sha = e["content_sha256"]
            e["content_sha256"] = ("1" if sha[0] == "0" else "0") + sha[1:]
            path.write_text(json.dumps(tampered), encoding="utf-8")
            with pytest.raises(ValueError, match="integrity"):
                load_snapshot(path)


@settings(deadline=None, max_examples=12)
@given(sha=_snap_sha, tracks=st.lists(_snap_tracks, min_size=2, max_size=2, unique=True),
       hidden_first=st.booleans(), retired=st.booleans())
def test_snapshot_one_visibility_per_logical_id(sha, tracks, hidden_first, retired):
    e = _snap_entry("same", tracks[0], sha, is_private_anchor=hidden_first)
    with pytest.raises(ValueError, match="visibility"):
        _snap_build([e, replace(e, track=tracks[1], is_private_anchor=not hidden_first, retired=retired)])


# Each v2 exporter reads its own format; do not mock the loaders or use private assets.
_snap_examples = Path(__file__).resolve().parents[1] / "examples"
_snap_formats = {
    "kernel": ("tasks_v2_1/b21_agent_subagent_orchestration", ("B",)),
    "http": ("tasks_v2_1/c21_collab_task_board_service", ("C",)),
    "program": ("tasks_v2_2/c22_rs_content_snapshot_cli", ("C",)),
    "paired": ("tasks_v2_1/a21_oss_urllib3_stream_decoder_eof", ("A1", "A2")),
}


def _snap_copy_bundle(kind, dst, tid, flag):
    shutil.copytree(_snap_examples / _snap_formats[kind][0], dst,
                    ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    path = dst / "task.json"
    metadata = json.loads(path.read_text(encoding="utf-8"))
    metadata.update(task_id=tid, private_anchor=flag)
    path.write_text(json.dumps(metadata), encoding="utf-8")


def _snap_export(kind, task, out, part):
    if kind == "paired":
        return export_paired_a_task(task, out, part=part)
    return {"kernel": track_b_kernel.export_design_kernel_task, "program": export_program_service_task,
            "http": export_http_service_task}[kind](task, out)


@pytest.mark.parametrize("kind", _snap_formats)
@settings(deadline=None, max_examples=5)
@given(bad=st.sampled_from((None, 0, 1, "false", "true")))
def test_snapshot_exporters_reject_private_and_nonboolean_before_output(kind, bad):
    with TemporaryDirectory() as tmp:
        for index, flag in enumerate([True, bad]):
            task = Path(tmp) / f"bundle{index}"
            _snap_copy_bundle(kind, task, "sample", flag)
            for part in _snap_formats[kind][1]:
                out = Path(tmp) / f"export_{index}_{part}"
                with pytest.raises(ValueError, match=("(?i)private anchor" if flag is True else "boolean")):
                    _snap_export(kind, task, out, part)
                assert not out.exists(), "refusal must precede even creation of the export directory"


@pytest.mark.parametrize("kind", _snap_formats)
def test_snapshot_scan_combines_explicit_and_metadata_anchor_flags(kind, tmp_path):
    root = tmp_path / "inputs"
    expected = {}
    explicit = []
    for flag in (False, True):
        for listed in (False, True):
            tid = f"item_{int(flag)}_{int(listed)}"
            if listed:
                explicit.append(tid)
            _snap_copy_bundle(kind, root / tid, tid, flag)
            for track in _snap_formats[kind][1]:
                expected[track, tid] = flag or listed
    scan = build_snapshot_from_tasks_dir(root, snapshot_version="scan", created_date=_snap_date,
                                         private_anchor_ids=explicit)
    assert {(e.track, e.task_id): e.is_private_anchor for e in scan.entries} == expected
    assert set(scan.expected_roster()) == {k for k, hidden in expected.items() if not hidden}


@settings(deadline=None, max_examples=15)
@given(sha=_snap_sha, pos=st.integers(0, 63),
       length=st.sampled_from((0, 1, 40, 62, 63, 65, 66, 128)), bad_char=st.sampled_from("ghz?/ "))
def test_snapshot_rejects_malformed_content_digests(sha, pos, length, bad_char):
    for bad in (sha[:pos] + "F" + sha[pos+1:], (sha * 2)[:length], sha[:pos] + bad_char + sha[pos+1:]):
        with pytest.raises(ValueError, match="content_sha256"):
            _snap_entry("check", "B", bad)


def _snap_report(e):
    return {"task_id": e.task_id, "track": e.track, "family": e.family, "tier": e.tier,
            "quadrant": e.quadrant, "origin_date": e.origin_date, "content_sha256": e.content_sha256,
            "verdict": "PASS", "termination_reason": "COMPLETED", "coverage": ["A2_F2P(1/1)", "A2_P2P(1/1)"]}


@settings(deadline=None, max_examples=16)
@given(shas=st.lists(_snap_sha, min_size=2, max_size=6), data=st.data())
def test_snapshot_summary_only_attests_matching_report_digests(shas, data):
    entries = [_snap_entry(f"pair-{i}", "A2", sha) for i, sha in enumerate(shas)]
    snap = _snap_build(entries)
    reports = [_snap_report(e) for e in entries]
    assert scoring.summarize_reports(reports)["content_digest_verified"] is False
    assert scoring.summarize_reports(reports, snapshot=snap)["content_digest_verified"] is True
    assert scoring.summarize_reports(reports, snapshot=snap, require_content_digest=True)["content_digest_verified"] is True
    target = data.draw(st.integers(0, len(reports)-1))
    sha = reports[target].pop("content_sha256")
    assert scoring.summarize_reports(reports, snapshot=snap)["content_digest_verified"] is False
    with pytest.raises(ValueError, match="missing required content_sha256"):
        scoring.summarize_reports(reports, snapshot=snap, require_content_digest=True)
    reports[target]["content_sha256"] = ("1" if sha[0] == "0" else "0") + sha[1:]
    for strict in (False, True):
        with pytest.raises(ValueError, match="mismatches snapshot content_sha256"):
            scoring.summarize_reports(reports, snapshot=snap, require_content_digest=strict)


@settings(deadline=None, max_examples=16)
@given(ids=st.lists(st.integers(0, 999), unique=True, min_size=5, max_size=9), data=st.data())
def test_snapshot_revision_retires_logical_ids_atomically(ids, data):
    # Two retired A1/A2 pairs (one public, one private), a retired B/C pair,
    # surviving public tasks and optional other retirees. The input order varies.
    ids = [f"item_{i}_end" for i in ids]
    entries = []
    retiring = set(ids[:3])
    for i, tid in enumerate(ids):
        hidden = i == 1 or (i > 4 and data.draw(st.booleans()))
        parts = (("A1", "A2") if i in (0, 1) else ("B", "C") if i == 2 else ("C",) if i == 3
                 else data.draw(st.sampled_from((("A1", "A2"), ("B", "C"), ("C",), ("B",)))))
        sha = data.draw(_snap_sha)
        entries.extend(_snap_entry(tid, part, sha, is_private_anchor=hidden) for part in parts)
        if i > 3 and data.draw(st.booleans()):
            retiring.add(tid)
    base = _snap_build(data.draw(st.permutations(entries)))
    notes = "retire " + ",".join(sorted(retiring))
    rev = create_snapshot_revision(base, revised_version="test-v2", created_date=_snap_date,
                                   retired_ids=retiring, retired_reason="cohort_rotation", revision_notes=notes)
    assert rev.parent_snapshot_sha256 == base.snapshot_sha256
    assert rev.parent_version == base.snapshot_version
    assert not any(e.retired for e in base.entries)
    assert rev.entries == tuple(replace(e, retired=True, retired_reason="cohort_rotation")
                                if e.task_id in retiring else e for e in base.entries)
    assert set(rev.active_entries(include_private_anchors=True)) == {e for e in entries if e.task_id not in retiring}
    public = rev.public_view()
    assert public["entries"] == [e.to_dict() for e in rev.entries if not e.is_private_anchor]
    wire = json.dumps(public)
    assert all(e.task_id not in wire for e in entries if e.is_private_anchor)
    assert set(rev.expected_roster()) == {(e.track, e.task_id) for e in entries
                                         if e.task_id not in retiring and not e.is_private_anchor}
    assert set(rev.expected_roster(include_retired=True)) == {(e.track, e.task_id) for e in entries
                                                             if not e.is_private_anchor}

# Joint scoring / design-kernel proof integrity (#5, #7; 076d4f20, f0373d0e).


_agg_labels = {"A": ("A1", "A2"), "C": ("sequential", "concurrent", "crash_recovery")}
_agg_proof = {
    "A1": ("A1_CERTIFIED(pos=2,neg=1,unknown_excluded=0)",),
    "A2": ("A2_F2P(1/1)", "A2_P2P(2/2)"),
    "sequential": ("SAMPLED(3)",),
    "concurrent": ("CONCURRENT_SAMPLED(2,max_in_flight=2)",),
    "crash_recovery": ("CRASH_RECOVERY(2/2)",),
}
# Ordered by severity, then by preferred termination reason within that verdict.
_agg_outcomes = (
    ("PASS", "COMPLETED"),
    ("INCONCLUSIVE", "CHECKER_BUDGET_EXCEEDED"),
    ("INCONCLUSIVE", "INFRA_ERROR"),
    ("INVALID", "COMPLETED"),
    ("INVALID", "COUNTEREXAMPLE_FOUND"),
    ("FAIL", "CANDIDATE_DEADLINE_VIOLATION"),
    ("FAIL", "COUNTEREXAMPLE_FOUND"),
)
_agg_rank = {v: i for i, v in enumerate(("PASS", "INCONCLUSIVE", "INVALID", "FAIL"))}


def _agg_component(label, outcome):
    verdict, reason = outcome
    report = dict(task_id="agg-item", family="family", origin_date="2026-01-01",
                  verdict=verdict, termination_reason=reason, score=int(verdict == "PASS"),
                  coverage=list(_agg_proof[label]) if verdict == "PASS" else [])
    if label in _agg_labels["C"]:
        return dict(report, track="C", profile=label)
    return dict(report, track=label)


def _agg_joint(track, reports):
    options = {"track_a_joint": True} if track == "A" else {"track_c_joint_profiles": _agg_labels["C"]}
    return scoring.summarize_reports(reports, **options)["tracks"][track]


def _agg_check_joint(track, values):
    labels = _agg_labels[track]
    reports = [_agg_component(label, val) for label, val in zip(labels, values)]
    # Input order is not severity order or required-component order.
    result = _agg_joint(track, reports[::-1])
    verdict, reason = max(values, key=_agg_outcomes.index)
    row, = result["families"][0]["tasks"]
    assert (row["verdict"], row["termination_reason"]) == (verdict, reason)
    detail = row["parts" if track == "A" else "profiles"]
    assert {key: (r["verdict"], r["termination_reason"]) for key, r in detail.items()} == dict(zip(labels, values))
    view = result["full_snapshot"]
    assert view["task_count"] == 1
    assert view["micro_avg"] == view["family_macro_avg"] == int(verdict == "PASS")
    assert view["verdict_counts"] == {v: int(v == verdict) for v in _agg_rank}
    assert view["infra_error_count"] == int(any(v[1] == "INFRA_ERROR" for v in values))
    assert view["candidate_deadline_violation_count"] == int(any(v[1] == "CANDIDATE_DEADLINE_VIOLATION" for v in values))
    return _agg_rank[row["verdict"]]


@settings(deadline=None, max_examples=40)
@given(values=st.tuples(*(st.sampled_from(_agg_outcomes) for _ in range(3))))
@example(values=(_agg_outcomes[2], _agg_outcomes[5], _agg_outcomes[6]))
@example(values=(_agg_outcomes[0],) * 3)
def test_joint_verdict_is_max_and_cannot_improve_on_component_worsening(values):
    for track, labels in _agg_labels.items():
        initial = values[:len(labels)]
        before = _agg_check_joint(track, initial)
        for i, current in enumerate(initial):
            for worse in _agg_outcomes:
                if _agg_rank[worse[0]] > _agg_rank[current[0]]:
                    after = _agg_check_joint(track, initial[:i] + (worse,) + initial[i + 1:])
                    assert after >= before


@settings(deadline=None, max_examples=8)
@given(outcome=st.sampled_from(_agg_outcomes))
def test_joint_rejects_each_missing_or_duplicate_component(outcome):
    for track, labels in _agg_labels.items():
        reports = [_agg_component(label, outcome) for label in labels]
        for i, rep in enumerate(reports):
            with pytest.raises(ValueError, match="(?i)missing"):
                _agg_joint(track, reports[:i] + reports[i + 1:])
            with pytest.raises(ValueError, match="(?i)duplicate"):
                _agg_joint(track, reports + [dict(rep)])


_agg_gates = ("gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving")
_agg_count = st.integers(min_value=1, max_value=200)


def _agg_evidence(mask, counts):
    # Deliberately reverse the insertion order. Attribution must use gate priority.
    return {
        name: dict(passed=ok, checks_run=n, failure=None if ok else f"failed-{name}",
                   counterexample=None if ok else {"witness": name})
        for name, ok, n in reversed(list(zip(_agg_gates, mask, counts)))
    }


def _agg_grade(mask, counts):
    bundle = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / "b21_agent_subagent_orchestration"
    evidence = _agg_evidence(mask, counts)
    # Mock only the worker boundary. The real grader owns its TemporaryDirectory,
    # builds the report, and chooses the first failure. No candidate is executed.
    with patch.object(track_b_kernel, "_stage_worker", side_effect=lambda path: path), \
         patch.object(track_b_kernel, "_run_worker", return_value={"status": "evaluated", "gates": evidence}):
        return track_b_kernel.grade_design_kernel_task(bundle, bundle / "solution_starter.py")


@pytest.mark.parametrize("mask", list(product((False, True), repeat=4)))
@settings(deadline=None, max_examples=3)
@given(counts=st.tuples(_agg_count, _agg_count, _agg_count, _agg_count))
def test_design_kernel_gate_truth_table_and_first_failure(mask, counts):
    report = _agg_grade(mask, counts)
    assert report["verification_mode"] == report["task_format"] == "v2_design_kernel"
    assert report["coverage"] == [f"SAMPLED({counts[-1]})"]
    assert report["stats"]["gates"] == _agg_evidence(mask, counts)
    assert report["score"] == int(all(mask))
    if all(mask):
        assert (report["verdict"], report["termination_reason"]) == ("PASS", "COMPLETED")
        assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
        assert report["counterexample"] is None
    else:
        first = _agg_gates[mask.index(False)]
        assert (report["verdict"], report["termination_reason"]) == ("FAIL", "COUNTEREXAMPLE_FOUND")
        assert report["error_kind"] == "GATE_FAILED"
        assert report["error_message"] == f"failed-{first}"
        assert report["counterexample"] == {"gate": first, "witness": first}
    validated, _ = scoring._validate_report(report, 0)
    assert validated["verification_mode"] == "v2_design_kernel"


@settings(deadline=None, max_examples=8)
@given(counts=st.tuples(_agg_count, _agg_count, _agg_count, _agg_count))
def test_scoring_rejects_forged_kernel_pass_and_wrong_mode(counts):
    report = _agg_grade((True,) * 4, counts)
    key = ("B", report["task_id"])
    roster = {key: {"verification_mode": "v2_design_kernel", "task_format": "v2_design_kernel"}}

    def _agg_score(rep):
        return scoring.summarize_reports([rep], expected_roster=roster)["tracks"]["B"]["full_snapshot"]

    assert _agg_score(report)["micro_avg"] == 1
    assert _agg_score({k: v for k, v in report.items() if k != "verification_mode"})["micro_avg"] == 1
    with pytest.raises(ValueError, match="verification_mode"):
        _agg_score(dict(report, verification_mode="exact"))
    # Use mode alone as discriminator too: rejecting an OPEN token must not
    # depend solely on the separate v2 task_format proof-schema check.
    for tok in ("OPEN_EXHAUSTIVE", "OPEN_BOUNDED_DEPTH(3)", "GATE_SAFETY", "GATE_ANTI_OVER_DEFENSE",
                "GATE_SELF_HEALING", "GATE_PARSIMONY"):
        only_mode = {k: v for k, v in report.items() if k != "task_format"}
        with pytest.raises(ValueError, match="cannot declare open_design"):
            scoring.summarize_reports([dict(only_mode, coverage=[tok])])
    with pytest.raises(ValueError, match="SAMPLED"):
        _agg_score(dict(report, coverage=[f"SAMPLED({counts[-1]+1})"]))
    for gate in _agg_gates:
        missing = deepcopy(report)
        del missing["stats"]["gates"][gate]
        with pytest.raises(ValueError, match="gates"):
            _agg_score(missing)
        for bad in (0, True, False):
            malformed = deepcopy(report)
            malformed["stats"]["gates"][gate]["checks_run"] = bad
            with pytest.raises(ValueError, match="successful result"):
                _agg_score(malformed)

# Scoring: binary verdicts, family weights, and the strict post-cutoff boundary.
@given(st.lists(st.tuples(st.integers(0, 3), st.booleans(), st.integers(1, 3)),
                min_size=1, max_size=16))
@settings(max_examples=40, deadline=None)
def test_family_macro_and_strict_post_cutoff(rows):
    reports = [
        {"track": "B", "task_id": f"t{i}", "family": f"f{family}",
         "origin_date": f"2025-01-0{day}", "verdict": "PASS" if passed else "FAIL",
         "termination_reason": "COMPLETED" if passed else "COUNTEREXAMPLE_FOUND",
         "coverage": ["EXHAUSTIVE"] if passed else []}
        for i, (family, passed, day) in enumerate(rows)
    ]
    track = scoring.summarize_reports(reports, knowledge_cutoff="2025-01-02")["tracks"]["B"]
    for name, selected in (("full_snapshot", rows), ("post_cutoff", [r for r in rows if r[2] > 2])):
        view = track[name]
        families = {f for f, _, _ in selected}
        rates = [sum(p for f, p, _ in selected if f == family) / sum(f == family for f, _, _ in selected)
                 for family in families]
        assert view["task_count"] == len(selected)
        assert view["family_count"] == len(families)
        assert view["family_macro_avg"] == (round(sum(rates) / len(rates), 6) if rates else None)
        assert view["micro_avg"] == (round(sum(p for _, p, _ in selected) / len(selected), 6) if selected else None)


# Runner cache (#8; 0e44a401 and 249a1eab).


def _runner_case(root, task_format, track=None):
    track = track or {"v2_design_kernel": "B", "v2_paired_a": "A2"}.get(task_format, "C")
    profile = "functional" if track == "C" else None
    item = runner._ScheduledItem(
        task_id="cache_case", task_dir=root / "tasks" / "cache_case", track=track,
        task_format=task_format, profile=profile, origin_date="2026-11-21",
        family="state_logic", tier=1, quadrant="client_interaction", content_sha256="a" * 64,
    )
    contestant = runner.ContestantSpec(command_template=("unused",), model="m", harness="h")
    cfg = runner.SuiteRunConfig(
        tasks_dir=item.task_dir.parent, out_dir=root / "local", tracks=(track,),
        track_c_profile="functional", sandbox=SandboxConfig(mode="docker", memory_mb=256),
    )
    return contestant, cfg, item


def _runner_report(item, policy_digest):
    # Valid completed, non-passing report; admission must not depend on being a PASS.
    rep = dict(task_id=item.task_id, track=item.track, task_format=item.task_format,
               origin_date=item.origin_date, family=item.family, tier=item.tier,
               quadrant=item.quadrant, content_sha256=item.content_sha256, verdict="INVALID",
               termination_reason="COMPLETED", coverage=[], score=0, official_eligible=False,
               runner_meta={"cache_policy_digest": policy_digest})
    if item.track == "C":
        key = "http_profile" if item.task_format == "v2_http_sqlite" else "program_profile"
        rep.update(profile="sequential", **{key: item.profile})
    elif item.track == "B":
        rep.update(verification_mode="v2_design_kernel")
    return rep


def _runner_cache_oracle(cfg, item, digest, rep, expected):
    """Inspect and look up identical bytes as sole local or sole external candidate."""
    local = cfg.out_dir
    archive = cfg.out_dir.parent / "external"
    reader = cfg.out_dir.parent / "empty-local"
    folder = item.track if item.track != "C" else f"C_{item.profile}"
    rel = Path("reports") / folder / f"{item.task_id}.report.json"
    raw = json.dumps(rep, sort_keys=True).encode("utf-8")
    for home, lookup_root, sources in ((local, local, ()), (archive, reader, (archive,))):
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        policy = replace(cfg, out_dir=lookup_root, cache_from_dirs=sources)
        assert runner._inspect_cached_report(path, item, digest, policy) == (
            rep if expected == "CACHE_HIT" else None, expected,
        )

        def lookup(c):
            return runner._lookup_cached_report(c.out_dir, c.cache_from_dirs, folder, item, digest, c)

        if expected == "CACHE_HIT":
            assert lookup(policy) == (rep, path, "CACHED_EXTERNAL" if sources else "CACHED")
            assert lookup(replace(policy, force_rerun=True)) == (None, None, "FORCE_RERUN")
        else:
            assert lookup(policy) == (None, None, expected)
        assert path.read_bytes() == raw
    assert not reader.exists()  # read-only external decision, no local report created


@pytest.mark.parametrize(
    ("task_format", "track"),
    [
        ("v2_design_kernel", "B"),
        ("v2_http_sqlite", "C"),
        ("v2_cli_daemon", "C"),
        ("v2_paired_a", "A2"),
        ("v2_paired_a", "A1"),
    ],
)
@settings(deadline=None, max_examples=5)
@given(units=st.integers(2, 32), tag=st.text(alphabet="abcdef0123456789", min_size=1, max_size=10),
       cap=st.floats(min_value=1e-6, max_value=1e5, allow_nan=False, allow_infinity=False))
def test_runner_policy_and_report_admission(task_format, track, units, tag, cap):
    with TemporaryDirectory() as temp:
        contestant, cfg, item = _runner_case(Path(temp).resolve(), task_format, track)
        digest = runner._compute_cache_policy_digest(contestant, cfg, item)
        rep = _runner_report(item, digest)
        assert cfg.contestant_timeout_seconds is None
        _runner_cache_oracle(cfg, item, digest, rep, "CACHE_HIT")

        # Change exactly one input at a time. memory_mb and image are the API
        # names for the Docker memory limit (256m vs 512m) and docker image.
        changed = [replace(cfg, sandbox=replace(cfg.sandbox, **delta)) for delta in (
            {"memory_mb": 512}, {"cpus": 1 + units / 32},
            {"pids_limit": 256 + units}, {"image": f"slb-cache:{tag}"},
        )]
        capped = replace(cfg, contestant_timeout_seconds=cap)
        assert capped.contestant_timeout_seconds == cap
        if track == "A1":
            # A1 runs formal in-process JSON validation (never Docker), so Docker-only
            # limits do not alter A1's policy digest while contestant timeout does.
            for other in changed:
                assert runner._compute_cache_policy_digest(contestant, other, item) == digest
            capped_digest = runner._compute_cache_policy_digest(contestant, capped, item)
            assert capped_digest != digest
            _runner_cache_oracle(capped, item, capped_digest, rep, "POLICY_MISMATCH")
        else:
            for other in [*changed, capped]:
                other_digest = runner._compute_cache_policy_digest(contestant, other, item)
                assert other_digest != digest, (item.track, item.task_format, other.sandbox, cap)
                _runner_cache_oracle(other, item, other_digest, rep, "POLICY_MISMATCH")

        _runner_cache_oracle(cfg, item, digest, {**rep, "content_sha256": "b" * 64}, "CONTENT_MISMATCH")
        _runner_cache_oracle(cfg, item, digest, {**rep, "verdict": "nonsense"}, "INVALID_CACHE")
        infra = {**rep, "verdict": "INCONCLUSIVE", "termination_reason": "INFRA_ERROR"}
        _runner_cache_oracle(cfg, item, digest, infra, "CACHE_HIT")
        _runner_cache_oracle(replace(cfg, retry_infra=True), item, digest, infra, "RETRY_INFRA")
        for field, wrong in (("family", "other-" + tag), ("origin_date", "2025-12-31"),
                             ("tier", 2), ("tier", True), ("quadrant", "other-" + tag)):
            _runner_cache_oracle(cfg, item, digest, {**rep, field: wrong}, "METADATA_MISMATCH")


@settings(deadline=None, max_examples=12)
@given(negative=st.floats(max_value=-1e-300, allow_infinity=False, allow_nan=False))
def test_runner_rejects_nonpositive_and_nonfinite_caps(negative):
    # Config construction alone; no paths created or child processes started.
    for bad in (negative, 0.0, -0.0, float("nan"), float("inf"), -float("inf")):
        with pytest.raises(ValueError, match="contestant_timeout_seconds"):
            runner.SuiteRunConfig(tasks_dir=Path("tasks"), out_dir=Path("unused"),
                                   contestant_timeout_seconds=bad)

# Paired A1 and program checkpoints (#9–11; f0506a26).


_grading_segment = st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,9}", fullmatch=True)
_grading_segments = st.lists(_grading_segment, min_size=1, max_size=6)


@given(submitted=_grading_segments, alias=_grading_segments, data=st.data())
@settings(deadline=None, max_examples=60)
def test_grading_alias_iff_contiguous_segments(submitted, alias, data):
    # Compare against a list oracle, independent of the matcher's string implementation.
    names = [s.casefold() for s in submitted]
    start = data.draw(st.integers(0, len(names) - 1))
    stop = data.draw(st.integers(start + 1, len(names)))
    candidate = ".".join(names)
    for query in (alias, submitted[start:stop], submitted):
        pattern = [s.casefold() for s in query]
        expected = any(names[i:i + len(pattern)] == pattern for i in range(len(names)))
        assert _identifier_matches_alias(candidate, ".".join(pattern)) == expected

    # True text substrings, but neither form starts/ends at both segment boundaries.
    target = ".".join(alias).lower()
    for fused in ("x" + target, target + "x", "x" + target + "x"):
        assert target in fused
        assert not _identifier_matches_alias(fused, target)


def _grading_apscheduler_submission(truth):
    sm = truth["state_machine"]
    return {
        "scenario_predictions": {
            sid: {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
            for sid, row in truth["scenarios"].items()
        },
        **{section: [aliases[0] for aliases in truth[section].values()]
           for section in ("state_carriers", "affected_entrypoints")},
        "reconstructed_state_machine": {
            "entity": sm["entity"], "states": sm["required_states"],
            "broken_invariant": sm["broken_invariant"],
            "transitions": list(sm["required_transitions"]),
        },
    }


@given(data=st.data())
@settings(deadline=None, max_examples=18)
def test_grading_exact_edge_status_conflict(data):
    task = (Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1"
            / "a21_oss_apscheduler_schedule_lease_recovery")
    truth = json.loads((task / "a1_ground_truth.json").read_text(encoding="utf-8"))
    submission = _grading_apscheduler_submission(truth)
    transitions = submission["reconstructed_state_machine"]["transitions"]
    edge = data.draw(st.sampled_from(transitions), label="required edge")
    # Exclude forbidden transitions, so a failure cannot be explained by a forbidden hit.
    alternatives = [dict(edge, status=s) for s in ("present_healthy", "present_buggy", "missing_recovery")
                    if s != edge["status"] and dict(edge, status=s) not in truth["state_machine"]["forbidden_transitions"]]
    conflict = data.draw(st.sampled_from(alternatives), label="conflicting row")
    expected_edge = [edge[k] for k in ("from_state", "event", "to_state")]
    with TemporaryDirectory() as td:
        path = Path(td) / "submission.json"

        def _grading_grade():
            path.write_text(json.dumps(submission), encoding="utf-8")
            return grade_paired_a1(task, path)

        assert _grading_grade()["verdict"] == "PASS"
        transitions.append(edge.copy())
        assert _grading_grade()["verdict"] == "PASS", "duplicate identical status is not a conflict"
        transitions.append(conflict)
        report = _grading_grade()
    assert report["verdict"] == "FAIL", report
    assert report["counterexample"]["kind"] == "state_machine_mismatch"
    breakdown = report["state_machine_breakdown"]
    assert not breakdown["matched"]
    assert breakdown["missing_transitions"] == breakdown["forbidden_transitions_present"] == []
    assert breakdown["conflicting_transition_statuses"] == [expected_edge]
    assert report["counterexample"]["conflicting_transition_statuses"] == [expected_edge]


@pytest.mark.parametrize("profile", ["functional", "concurrent"])
@given(names=st.lists(st.sampled_from(("open", "commit", "close", "retry", "verify")), max_size=12),
       max_in_flight=st.integers(2, 12))
@example(names=[], max_in_flight=2)
@example(names=["open", "commit", "open"], max_in_flight=4)
@settings(deadline=None, max_examples=15)
def test_grading_profile_requires_recorded_checkpoints(profile, names, max_in_flight):
    def _grading_record(ctx):
        for name in names:
            ctx.checkpoint(name)

    spec = SimpleNamespace(functional=_grading_record, concurrent=_grading_record,
                           max_in_flight=max_in_flight)
    with TemporaryDirectory() as td:
        ctx = ProgramServiceContext(candidate_dir=Path(td), workdir=Path(td), language="go",
                                    deadline=time.monotonic() + 60)
        report = _evaluate_profile(spec, profile, ctx)
    distinct = list(dict.fromkeys(names))
    assert report["details"]["checkpoints"] == distinct
    k = len(distinct)
    if not k:
        assert report["verdict"] == "INCONCLUSIVE"
        assert report["termination_reason"] == "INFRA_ERROR"
        assert report["coverage"] == []  # No fabricated SAMPLED(1) or CONCURRENT_SAMPLED(1,...).
    else:
        assert report["verdict"] == "PASS"
        assert report["termination_reason"] == "COMPLETED"
        token = f"SAMPLED({k})" if profile == "functional" else f"CONCURRENT_SAMPLED({k},max_in_flight={max_in_flight})"
        assert report["coverage"] == [token]

# #12/#13: grading isolation determines admissibility of a v2 eligibility claim;
# runner provenance is an independent veto on including the row in official scores.
_OFFICIAL = "official_isolated_docker"
_HOST = "local_host_runner"
_V2_FORMATS = ("v2_design_kernel", "v2_http_sqlite", "v2_cli_daemon")


def _provenance_report(fmt, outcome):
    verdict, reason = outcome
    rep = {"task_id": "provenance", "family": "testing", "origin_date": "2025-01-01",
           "track": "B", "verdict": verdict, "termination_reason": reason}
    if fmt is not None:
        rep["task_format"] = fmt
    if fmt in ("v2_http_sqlite", "v2_cli_daemon"):
        rep.update(track="C", profile="sequential")
        rep["http_profile" if fmt == "v2_http_sqlite" else "program_profile"] = "functional"
    elif fmt == "v2_paired_a":
        rep["track"] = "A1"
    return rep


@given(outcome=st.sampled_from([("INVALID", "COMPLETED"), ("INCONCLUSIVE", "INFRA_ERROR"),
                                ("FAIL", "COUNTEREXAMPLE_FOUND")]))
@settings(max_examples=3, deadline=None)
def test_official_eligibility_and_host_provenance(outcome):
    # Enumerate the finite policy table, rather than hoping random draws hit the
    # crucial case of a hardened grader fed by a contestant run on the host.
    for fmt, isolation, runner, overridden, eligible in product(
        (*_V2_FORMATS, "v2_paired_a", None),
        (_OFFICIAL, _HOST, "docker_unhardened", "trusted_local_subprocess", None),
        (_HOST, _OFFICIAL, None), (True, False, None), (True, False),
    ):
        rep = _provenance_report(fmt, outcome)
        rep["official_eligible"] = eligible
        if isolation is not None:
            rep["isolation_mode"] = isolation
        if runner is not None:
            rep["runner_meta"] = {"runner_isolation_mode": runner}
        if overridden is not None:
            rep["policy_overridden"] = overridden
        valid = (
            not (eligible and outcome[1] == "INFRA_ERROR")
            and (fmt not in _V2_FORMATS or not eligible or (isolation == _OFFICIAL and not overridden))
        )
        if valid:
            validated, _ = scoring._validate_report(rep, 0)
            assert validated["official_eligible"] is eligible
        else:
            with pytest.raises(ValueError):
                scoring._validate_report(rep, 0)
        if not valid or not eligible or overridden or runner == _HOST or isolation in (_HOST, "trusted_local_subprocess"):
            with pytest.raises(ValueError):
                scoring.summarize_reports([rep], require_official=True)
        elif isolation == _OFFICIAL:
            assert scoring.summarize_reports([rep], require_official=True)["total_reports"] == 1


def test_adversarial_hardening_guards_stay_locked(tmp_path):
    """Permanent regression lock for the isolated adversarial review findings."""
    import os
    from slb.profile import observe_track_b_safety_gate

    # 1. Shared free-form retired_reason mentioning a private sentinel must not leak in public_view().
    pub_e = _snap_entry("pub_keep", "A1", "a" * 64)
    priv_e = _snap_entry("secret_canary_77", "A1", "b" * 64, is_private_anchor=True)
    base = _snap_build([pub_e, replace(pub_e, track="A2"), priv_e, replace(priv_e, track="A2")])
    rev = create_snapshot_revision(
        base, revised_version="test-v2", created_date=_snap_date,
        retired_ids=["pub_keep", "secret_canary_77"],
        retired_reason="retire secret_canary_77 alongside pub_keep",
        revision_notes="admin secret_canary_77",
    )
    assert "secret_canary_77" not in json.dumps(rev.public_view())

    # 2. Raw expected_roster must reject malformed non-64-hex content_sha256.
    with pytest.raises(ValueError, match="invalid content_sha256"):
        scoring.summarize_reports(
            [{"task_id": "x", "track": "B", "family": "f", "origin_date": _snap_date,
              "verdict": "PASS", "termination_reason": "COMPLETED", "coverage": ["EXHAUSTIVE"],
              "content_sha256": "not-a-digest"}],
            expected_roster={("B", "x"): {"content_sha256": "not-a-digest"}},
            require_content_digest=True,
        )

    # 3. observe_track_b_safety_gate requires strict boolean `passed`.
    assert observe_track_b_safety_gate({"stats": {"gates": {"gate1_safety": {"checks_run": 1, "passed": "false"}}}}) is None
    assert observe_track_b_safety_gate({"stats": {"gates": {"gate1_safety": {"checks_run": 1}}}}) is None

    # 4. Content-bound A1 oracle cache detects valid same-size + restored-mtime truth edits.
    src = Path(__file__).resolve().parents[1] / "examples/tasks_v2_1/a21_oss_apscheduler_schedule_lease_recovery"
    dst = tmp_path / "a1_copy"
    shutil.copytree(src, dst)
    gt_path = dst / "a1_ground_truth.json"
    gt = json.loads(gt_path.read_text(encoding="utf-8"))
    sub_p = tmp_path / "sub.json"
    sub_p.write_text(json.dumps(_grading_apscheduler_submission(gt)), encoding="utf-8")
    assert grade_paired_a1(dst, sub_p)["verdict"] == "PASS"
    orig_st = gt_path.stat()
    orig_txt = gt_path.read_text(encoding="utf-8")
    sid = next(k for k, v in gt["scenarios"].items() if v["violates_contract"])
    gt["scenarios"][sid]["base_outcome"] = gt["scenarios"][sid]["fixed_outcome"]
    gt["scenarios"][sid]["violates_contract"] = False
    revised = json.dumps(gt, separators=(",", ":"))
    revised += " " * (len(orig_txt) - len(revised))
    gt_path.write_text(revised, encoding="utf-8")
    os.utime(gt_path, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    assert gt_path.stat().st_size == orig_st.st_size and gt_path.stat().st_mtime_ns == orig_st.st_mtime_ns
    assert grade_paired_a1(dst, sub_p)["verdict"] == "FAIL"

    # 5. Canonical no-op revision (verification_mode None -> "exact") must be rejected.
    b_entry = _snap_entry("b_exact", "B", "d" * 64, verification_mode=None)
    b_snap = _snap_build([b_entry])
    with pytest.raises(ValueError, match="no actual changes"):
        create_snapshot_revision(
            b_snap, revised_version="test-v2", created_date=_snap_date,
            updated_entries=[replace(b_entry, verification_mode="exact")],
            revision_notes="canonical no-op must fail",
        )
