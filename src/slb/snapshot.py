"""Immutable benchmark snapshots, private rolling anchor half-replacement, and revision lineage.

Implements Proposal v1.0 §5.4 & §6.3:
- Builds immutable versioned snapshots (`BenchmarkSnapshot`) over Formal Core (Track B/C) and
  Real-World Wild (Track A1/A2) task pools with canonical SHA-256 content digests.
- Canonical symlink-safe inventory hashing:
  * Excludes cache directories strictly on relative path components (never parent directories).
  * Rejects symlinked task dirs or symlinked files inside task bundles.
  * For Track A2 tasks, binds the digest to the pinned Git tree OID (`base_commit^{tree}`) plus
    frozen metadata and patches (invariant to bare vs normal repo layout and dirty worktrees).
- Computes family-weighted Tier 1/2/3 diagnostics plus per-track and per-quadrant counts, and
  exposes `public_view()` stripping all private holdout anchor identities.
- Supports atomic private holdout rolling anchor half-replacement (`roll_private_anchor_holdout`):
  validates prior/pool integrity, keeps multi-track entries of the same `task_id` together, marks
  retired copies with `retired=True`, avoids recently retired families, and rejects under-filled pools.
- Supports cryptographically parent-bound snapshot revisions (`parent_snapshot_sha256`, non-empty
  actual updates, no silent roster/anchor flips) and `load_snapshot()` for verified CLI summarization.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from slb.core import MAX_IR_FILE_BYTES, parse_json_str
from slb.scoring import parse_strict_iso_date

_CACHE_DIR_NAMES = frozenset({".git", "__pycache__", ".pytest_cache"})


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _require_canonical_str(val: Any, label: str) -> str:
    if not isinstance(val, str) or not val or val != val.strip():
        raise ValueError(f"{label} must be a non-empty string without leading/trailing whitespace, got {val!r}")
    return val


def compute_submission_sha256(path: Path) -> str:
    """Bind every profile to the same file or workspace, including file names and executable bits."""
    digest = hashlib.sha256()
    if any(part.is_symlink() for part in reversed((path, *path.parents))) or not path.exists():
        raise ValueError(f"Missing or symlinked Track C submission: {path}")
    for entry in sorted(path.rglob("*")) if path.is_dir() else (path,):
        if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
            raise ValueError(f"Expected a regular Track C submission entry: {entry}")
        name = entry.relative_to(path).as_posix()
        content = None
        if entry.is_file():
            with entry.open("rb") as stream:
                content = hashlib.file_digest(stream, "sha256").hexdigest()
        digest.update(json.dumps([name, content, entry.stat().st_mode & 0o111]).encode())
    return digest.hexdigest()


def _hash_task_dir(task_dir: Path) -> str:
    """Deterministic symlink-safe canonical inventory SHA-256 over a Track B/C task bundle."""
    if task_dir.is_symlink():
        raise ValueError(f"Refusing symlinked task directory: {task_dir}")
    root = task_dir.resolve()
    inventory: List[Dict[str, Any]] = []
    for p in sorted(root.rglob("*")):
        rel_path = p.relative_to(root)
        if any(part in _CACHE_DIR_NAMES for part in rel_path.parts):
            continue
        if p.is_symlink():
            raise ValueError(f"Refusing symlink inside task bundle: {p}")
        if p.is_file():
            data = p.read_bytes()
            inventory.append(
                {
                    "path": rel_path.as_posix(),
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )
    inventory.sort(key=lambda r: r["path"])
    return _canonical_sha256({"format": "slb.task_inventory/0.1", "files": inventory})


def _hash_a2_task(bundle: Any) -> str:
    """Deterministic SHA-256 for a Track A2 bundle bound to pinned Git tree OID + frozen files.

    Independent of bare vs normal repo layout, `.git` packfiles, or dirty working tree files.
    """
    from slb.track_a.a2_grader import compute_a2_base_tree_oid

    tree_oid = compute_a2_base_tree_oid(bundle.repo_path, bundle.base_commit)
    meta_bytes = (bundle.task_dir / "task.json").read_bytes()
    prompt_bytes = bundle.prompt_path.read_bytes()
    payload = {
        "format": "slb.a2_inventory/0.1",
        "base_commit": bundle.base_commit,
        "base_tree_oid": tree_oid,
        "task_json_sha256": hashlib.sha256(meta_bytes).hexdigest(),
        "prompt_sha256": hashlib.sha256(prompt_bytes).hexdigest(),
        "test_patch_sha256": hashlib.sha256(bundle.test_patch_text.encode("utf-8")).hexdigest(),
        "ground_truth_patch_sha256": hashlib.sha256(bundle.ground_truth_patch_text.encode("utf-8")).hexdigest(),
    }
    return _canonical_sha256(payload)


def _hash_paired_a_task(bundle: Any) -> str:
    """Deterministic SHA-256 for a v2 paired Track A (A1 + A2) bundle bound to pinned Git tree OID."""
    from slb.track_a.a2_grader import compute_a2_base_tree_oid

    tree_oid = compute_a2_base_tree_oid(bundle.repo_bare_path, bundle.base_commit)
    payload = {
        "format": "slb.v2_paired_a_inventory/0.1",
        "base_commit": bundle.base_commit,
        "base_tree_oid": tree_oid,
        "task_json_sha256": hashlib.sha256((bundle.task_dir / "task.json").read_bytes()).hexdigest(),
        "a1_prompt_sha256": hashlib.sha256(bundle.a1.prompt_path.read_bytes()).hexdigest(),
        "a1_scenarios_sha256": hashlib.sha256(bundle.a1.scenarios_path.read_bytes()).hexdigest(),
        "a1_schema_sha256": hashlib.sha256(bundle.a1.schema_path.read_bytes()).hexdigest(),
        "a1_ground_truth_sha256": hashlib.sha256(bundle.a1.ground_truth_path.read_bytes()).hexdigest(),
        "a1_runner_sha256": hashlib.sha256(bundle.a1.runner_path.read_bytes()).hexdigest(),
        "a2_prompt_sha256": hashlib.sha256(bundle.a2.prompt_path.read_bytes()).hexdigest(),
        "a2_test_patch_sha256": hashlib.sha256(bundle.a2.test_patch_path.read_bytes()).hexdigest(),
        "a2_ground_truth_patch_sha256": hashlib.sha256(bundle.a2.ground_truth_patch_path.read_bytes()).hexdigest(),
    }
    if getattr(bundle.a1, "reference_repro_path", None) is not None:
        repro_path = bundle.a1.reference_repro_path
        with repro_path.open("rb") as fh:
            repro_bytes = fh.read(256 * 1024 + 1)
        if len(repro_bytes) > 256 * 1024:
            raise ValueError(f"a1.reference_repro_path exceeds bounded hashing limit: {repro_path}")
        payload["a1_reference_repro_sha256"] = hashlib.sha256(repro_bytes).hexdigest()
    return _canonical_sha256(payload)


def compute_task_content_sha256(task_dir: Union[str, Path]) -> str:
    """Compute canonical content SHA-256 for any Track B/C, Track A2, or v2 task bundle."""
    p = Path(task_dir)
    meta = json.loads((p / "task.json").read_text(encoding="utf-8"))
    fmt = meta.get("task_format")
    if fmt == "v2_paired_a":
        from slb.v2.track_a_paired import load_paired_a_task
        return _hash_paired_a_task(load_paired_a_task(p))
    if meta.get("track") == "A2":
        from slb.track_a.a2_grader import load_a2_task
        return _hash_a2_task(load_a2_task(p))
    return _hash_task_dir(p)


_VALID_SNAPSHOT_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_PUBLIC_RETIREMENT_REASONS = frozenset({
    "graduated_all_pass",
    "cohort_rotation",
    "verifier_superseded",
    "contamination_retired",
    "deprecated",
})
# Historical frozen public manifests published before `public_snapshot_sha256` existed:
# `(declared snapshot_sha256, private_anchor_count) -> canonical public projection payload sha256`.
_LEGACY_UNSIGNED_PUBLIC_MANIFESTS: Dict[Tuple[str, int], str] = {
    # examples/snapshots/v2026.11.0.public.json
    ("fdaab5c4c52722caa3dca6992fd21fabe9a30870fae427658f4db7c98907a250", 3):
        "73b5c6840753a9d31bb5a425623ace00f58e8bfe2d0995b868392b87cb6ce062",
    # examples/snapshots/v2026.12.0.public.json
    ("52aa94b734910aa706e40957a24f0561bea375aad9543ae497caa3392218a096", 2):
        "06d49e0c6acc34a12f7b4218a6ce299457f869acc6b8f3293df78cc786a74e06",
    # examples/snapshots/v2026.12.1.public.json
    ("40ad973d2bae968f2cc14be256d8a8602b0cda05276e8e4cd2fc698387ba9cf7", 6):
        "0abd58ce7640e9f0d09f0acf95d887c45b0ff76f97aee098902a0c212278ed1a",
    # examples/snapshots/v2027.01.0.public.json
    ("7846c7585adff28a9879e45a75ecdf479cdf0648a3fa503411e94e56b97263d1", 0):
        "7846c7585adff28a9879e45a75ecdf479cdf0648a3fa503411e94e56b97263d1",
    # examples/snapshots/v2027.01.0_delta.public.json
    ("3fccb284084956a7f9fb90d9fc5fcb38e13b249e7d7144b0313a9c4354e4499e", 0):
        "3fccb284084956a7f9fb90d9fc5fcb38e13b249e7d7144b0313a9c4354e4499e",
    # examples/snapshots/v2027.02.0.public.json
    ("b93c270c9b24a3c070b60c38d125cdbc7bfda08e993467e6c695fc127a806c9b", 0):
        "b93c270c9b24a3c070b60c38d125cdbc7bfda08e993467e6c695fc127a806c9b",
    # examples/snapshots/v2027.02.0_delta.public.json
    ("0c0181c4a826fe85b24c99eaa1709e49d3836c5ec4313293d9e582c4353de574", 0):
        "0c0181c4a826fe85b24c99eaa1709e49d3836c5ec4313293d9e582c4353de574",
}


def _public_view_commitment(
    public_payload: Dict[str, Any], *, hidden_count: int, admin_snapshot_sha256: str
) -> str:
    return _canonical_sha256({
        "view": "public",
        **public_payload,
        "private_anchor_count": hidden_count,
        "snapshot_sha256": admin_snapshot_sha256,
    })


@dataclass(frozen=True)
class SnapshotEntry:
    task_id: str
    track: str  # "B" | "C" | "A1" | "A2"
    family: str
    tier: int
    quadrant: str
    origin_date: str
    content_sha256: str
    is_private_anchor: bool = False
    retired: bool = False
    verification_mode: Optional[str] = None
    retired_reason: Optional[str] = None

    def __post_init__(self) -> None:
        _require_canonical_str(self.task_id, "snapshot_entry.task_id")
        if not _VALID_SNAPSHOT_TASK_ID_RE.match(self.task_id):
            raise ValueError(
                f"Invalid snapshot_entry.task_id {self.task_id!r}; must match ^[A-Za-z0-9][A-Za-z0-9_-]*$"
            )
        if self.track not in ("B", "C", "A1", "A2"):
            raise ValueError(f"Unsupported snapshot track {self.track!r}")
        _require_canonical_str(self.family, f"snapshot_entry[{self.task_id}].family")
        if not isinstance(self.tier, int) or isinstance(self.tier, bool) or not (1 <= self.tier <= 3):
            raise ValueError(f"Invalid tier {self.tier!r}")
        _require_canonical_str(self.quadrant, f"snapshot_entry[{self.task_id}].quadrant")
        parse_strict_iso_date(self.origin_date, f"snapshot_entry[{self.task_id}].origin_date")
        if not isinstance(self.content_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.content_sha256):
            raise ValueError(f"snapshot_entry[{self.task_id}].content_sha256 must be 64 lowercase hex digits")
        if not isinstance(self.is_private_anchor, bool):
            raise ValueError(f"is_private_anchor must be bool, got {self.is_private_anchor!r}")
        if not isinstance(self.retired, bool):
            raise ValueError(f"retired must be bool, got {self.retired!r}")
        if self.retired_reason is not None:
            _require_canonical_str(self.retired_reason, f"snapshot_entry[{self.task_id}].retired_reason")
            if not self.retired:
                raise ValueError("retired_reason requires retired=True")
        if self.verification_mode is not None:
            if self.verification_mode not in ("exact", "open_design", "v2_design_kernel"):
                raise ValueError(f"Unsupported verification_mode {self.verification_mode!r}")
            if self.track != "B":
                raise ValueError(
                    f"verification_mode={self.verification_mode!r} is only valid for Track B entries"
                )

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "task_id": self.task_id,
            "track": self.track,
            "family": self.family,
            "tier": self.tier,
            "quadrant": self.quadrant,
            "origin_date": self.origin_date,
            "content_sha256": self.content_sha256,
            "is_private_anchor": self.is_private_anchor,
            "retired": self.retired,
        }
        # Omit default/exact verification_mode to preserve historical v2026.11.0 snapshot SHA-256 bit-for-bit.
        if self.verification_mode is not None and self.verification_mode != "exact":
            out["verification_mode"] = self.verification_mode
        if self.retired_reason is not None:
            out["retired_reason"] = self.retired_reason
        return out


@dataclass(frozen=True)
class BenchmarkSnapshot:
    snapshot_version: str
    created_date: str
    entries: Tuple[SnapshotEntry, ...]
    snapshot_sha256: str
    parent_version: Optional[str] = None
    parent_snapshot_sha256: Optional[str] = None
    revision_notes: str = ""
    hidden_private_anchor_count: int = 0
    declared_admin_snapshot_sha256: Optional[str] = None

    def active_entries(self, *, include_private_anchors: bool = False) -> Tuple[SnapshotEntry, ...]:
        return tuple(
            e
            for e in self.entries
            if not e.retired and (include_private_anchors or not e.is_private_anchor)
        )

    def private_anchors(self) -> Tuple[SnapshotEntry, ...]:
        return tuple(e for e in self.entries if not e.retired and e.is_private_anchor)

    def family_tier_distribution(self) -> Dict[str, Any]:
        """Compute Proposal §6.3 family-weighted Tier 1 / Tier 2 / Tier 3 proportions on active public entries."""
        fam_tiers: Dict[str, Set[int]] = defaultdict(set)
        for e in self.active_entries(include_private_anchors=False):
            fam_tiers[e.family].add(e.tier)
        total_fams = len(fam_tiers)
        counts = {1: 0, 2: 0, 3: 0}
        for tiers in fam_tiers.values():
            counts[max(tiers)] += 1
        ratios = {
            f"tier_{t}": (round(counts[t] / total_fams, 4) if total_fams else 0.0) for t in (1, 2, 3)
        }
        return {
            "family_count": total_fams,
            "family_tier_counts": {f"tier_{t}": counts[t] for t in (1, 2, 3)},
            "family_tier_ratios": ratios,
        }

    def track_and_quadrant_counts(self, *, include_private_anchors: bool = False) -> Dict[str, Dict[str, int]]:
        by_track: Dict[str, int] = defaultdict(int)
        by_quadrant: Dict[str, int] = defaultdict(int)
        for e in self.active_entries(include_private_anchors=include_private_anchors):
            by_track[e.track] += 1
            by_quadrant[e.quadrant] += 1
        return {
            "by_track": dict(sorted(by_track.items())),
            "by_quadrant": dict(sorted(by_quadrant.items())),
        }

    def expected_roster(
        self,
        *,
        include_private_anchors: bool = False,
        tracks_filter: Optional[Sequence[str]] = None,
        include_retired: bool = False,
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """Export `(track, task_id) -> metadata` roster (with `content_sha256`) for `summarize_reports`."""
        tset = set(tracks_filter) if tracks_filter else None
        roster: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for e in self.entries:
            if (e.retired and not include_retired) or (e.is_private_anchor and not include_private_anchors):
                continue
            if tset is not None and e.track not in tset:
                continue
            entry_meta: Dict[str, Any] = {
                "family": e.family,
                "origin_date": e.origin_date,
                "quadrant": e.quadrant,
                "tier": e.tier,
                "content_sha256": e.content_sha256,
            }
            if e.verification_mode is not None:
                entry_meta["verification_mode"] = e.verification_mode
            elif e.track == "B":
                entry_meta["verification_mode"] = "exact"
            roster[(e.track, e.task_id)] = entry_meta
        return roster

    def public_view(self) -> Dict[str, Any]:
        """Expose active and retired public entries without revealing any private anchors."""
        private_entries = [e for e in self.entries if e.is_private_anchor]
        raw_public_entries = [e for e in self.entries if not e.is_private_anchor]
        hidden_count = max(len(private_entries), self.hidden_private_anchor_count)
        if hidden_count > 0:
            private_ids = {e.task_id.lower() for e in private_entries}
            public_entries = [
                replace(e, retired_reason=None)
                if (
                    e.retired_reason is not None
                    and (
                        e.retired_reason not in _PUBLIC_RETIREMENT_REASONS
                        or any(pid in e.retired_reason.lower() for pid in private_ids)
                    )
                )
                else e
                for e in raw_public_entries
            ]
        else:
            public_entries = raw_public_entries
        # Free-form admin notes may identify even a retired private task.
        public_payload = _snapshot_payload(
            self.snapshot_version, self.created_date, self.parent_version, self.parent_snapshot_sha256,
            "" if hidden_count else self.revision_notes, public_entries,
        )
        admin_sha = self.declared_admin_snapshot_sha256 or self.snapshot_sha256
        retired_count = sum(e.retired for e in public_entries)
        active_count = len(public_entries) - retired_count
        tq = self.track_and_quadrant_counts(include_private_anchors=False)
        return {
            "schema_version": "0.1",
            "view": "public",
            **public_payload,
            "public_snapshot_sha256": _public_view_commitment(
                public_payload, hidden_count=hidden_count, admin_snapshot_sha256=admin_sha,
            ),
            "snapshot_sha256": admin_sha,
            "active_count": active_count,
            "active_entry_count": active_count,
            "retired_entry_count": retired_count,
            "private_anchor_count": hidden_count,
            "by_track": tq["by_track"],
            "by_quadrant": tq["by_quadrant"],
            "family_tier_distribution": self.family_tier_distribution(),
        }

    def to_dict(self) -> Dict[str, Any]:
        if self.hidden_private_anchor_count > 0:
            raise ValueError(
                "Cannot serialize a stripped public projection with hidden private anchors as admin_full; "
                "use public_view() instead"
            )
        tq = self.track_and_quadrant_counts(include_private_anchors=False)
        retired_count = sum(e.retired for e in self.entries)
        return {
            "schema_version": "0.1",
            "view": "admin_full",
            "snapshot_version": self.snapshot_version,
            "created_date": self.created_date,
            "parent_version": self.parent_version,
            "parent_snapshot_sha256": self.parent_snapshot_sha256,
            "revision_notes": self.revision_notes,
            "snapshot_sha256": self.snapshot_sha256,
            "active_count": len(self.active_entries(include_private_anchors=False)),
            "active_entry_count": len(self.entries) - retired_count,
            "retired_entry_count": retired_count,
            "private_anchor_count": sum(e.is_private_anchor for e in self.entries),
            "by_track": tq["by_track"],
            "by_quadrant": tq["by_quadrant"],
            "family_tier_distribution": self.family_tier_distribution(),
            "entries": [e.to_dict() for e in self.entries],
        }


def _snapshot_payload(version: str, created: str, parent: Optional[str], parent_sha: Optional[str],
                      notes: str, sorted_entries: Sequence[SnapshotEntry]) -> Dict[str, Any]:
    # Manifest diagnostics are intentionally excluded from the canonical digest.
    return {
        "snapshot_version": version,
        "created_date": created,
        "parent_version": parent,
        "parent_snapshot_sha256": parent_sha,
        "revision_notes": notes,
        "entries": [e.to_dict() for e in sorted_entries],
    }


def build_snapshot(
    *,
    snapshot_version: str,
    entries: Sequence[SnapshotEntry],
    created_date: Optional[str] = None,
    parent_version: Optional[str] = None,
    parent_snapshot_sha256: Optional[str] = None,
    revision_notes: str = "",
    _allow_empty: bool = False,
) -> BenchmarkSnapshot:
    _require_canonical_str(snapshot_version, "snapshot_version")
    if created_date is None:
        cdate = date.today().isoformat()
    else:
        cdate = created_date
    parse_strict_iso_date(cdate, "snapshot.created_date")
    if parent_version is not None:
        _require_canonical_str(parent_version, "parent_version")
    if parent_snapshot_sha256 is not None:
        _require_canonical_str(parent_snapshot_sha256, "parent_snapshot_sha256")
    if not isinstance(revision_notes, str):
        raise ValueError("revision_notes must be str")
    if not entries and not _allow_empty:
        raise ValueError("Snapshot entries must be non-empty")

    seen: Set[Tuple[str, str]] = set()
    visibility: Dict[str, bool] = {}
    sorted_entries = tuple(sorted(entries, key=lambda e: (e.track, e.task_id)))
    for e in sorted_entries:
        key = (e.track, e.task_id)
        if key in seen:
            raise ValueError(f"Duplicate entry in snapshot for {key}")
        seen.add(key)
        if visibility.setdefault(e.task_id, e.is_private_anchor) != e.is_private_anchor:
            raise ValueError(f"Inconsistent private anchor visibility across tracks for {e.task_id!r}")

    digest = _canonical_sha256(_snapshot_payload(
        snapshot_version, cdate, parent_version, parent_snapshot_sha256, revision_notes, sorted_entries,
    ))
    return BenchmarkSnapshot(
        snapshot_version=snapshot_version,
        created_date=cdate,
        entries=sorted_entries,
        snapshot_sha256=digest,
        parent_version=parent_version,
        parent_snapshot_sha256=parent_snapshot_sha256,
        revision_notes=revision_notes,
    )


def load_snapshot(path: Union[str, Path]) -> BenchmarkSnapshot:
    """Load and verify integrity (SHA-256) of a frozen snapshot manifest JSON file."""
    p = Path(path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Snapshot file not found: {p}")
    st = p.stat()
    if st.st_size > MAX_IR_FILE_BYTES:
        raise ValueError(f"Snapshot file {p} exceeds MAX_IR_FILE_BYTES={MAX_IR_FILE_BYTES}")
    raw = parse_json_str(p.read_text(encoding="utf-8"))
    public = raw.get("view") == "public"
    hidden_count = raw.get("private_anchor_count", 0)
    raw_entries = raw.get("entries")
    allow_empty_public = public and type(hidden_count) is int and hidden_count > 0
    if not isinstance(raw_entries, list) or (not raw_entries and not allow_empty_public):
        raise ValueError(f"Snapshot {p} missing non-empty 'entries' list")
    entries = [
        SnapshotEntry(
            task_id=e["task_id"],
            track=e["track"],
            family=e["family"],
            tier=e["tier"],
            quadrant=e["quadrant"],
            origin_date=e["origin_date"],
            content_sha256=e["content_sha256"],
            is_private_anchor=e.get("is_private_anchor", False),
            retired=e.get("retired", False),
            verification_mode=e.get("verification_mode"),
            retired_reason=e.get("retired_reason"),
        )
        for e in raw_entries
    ]
    rebuilt = build_snapshot(
        snapshot_version=raw.get("snapshot_version"),
        entries=entries,
        created_date=raw.get("created_date"),
        parent_version=raw.get("parent_version"),
        parent_snapshot_sha256=raw.get("parent_snapshot_sha256"),
        revision_notes=raw.get("revision_notes", ""),
        _allow_empty=allow_empty_public,
    )
    declared_sha = raw.get("snapshot_sha256")
    if public:
        if type(hidden_count) is not int or hidden_count < 0:
            raise ValueError(f"Invalid private_anchor_count in public snapshot {p}")
        if not isinstance(declared_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", declared_sha):
            raise ValueError(f"Invalid snapshot_sha256 in public snapshot {p}")
        if any(e.is_private_anchor for e in entries):
            raise ValueError(f"Public snapshot {p} contains a private anchor")
        if "public_snapshot_sha256" in raw:
            pub_sha = raw["public_snapshot_sha256"]
            if not isinstance(pub_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", pub_sha):
                raise ValueError(f"Invalid public_snapshot_sha256 in public snapshot {p}")
            expected_pub_sha = _public_view_commitment(
                _snapshot_payload(
                    rebuilt.snapshot_version,
                    rebuilt.created_date,
                    rebuilt.parent_version,
                    rebuilt.parent_snapshot_sha256,
                    rebuilt.revision_notes,
                    rebuilt.entries,
                ),
                hidden_count=hidden_count,
                admin_snapshot_sha256=declared_sha,
            )
            if pub_sha != expected_pub_sha:
                raise ValueError(f"Public snapshot integrity check failed for {p}: public_snapshot_sha256 mismatch")
            if hidden_count == 0 and declared_sha != rebuilt.snapshot_sha256:
                raise ValueError(
                    f"Snapshot integrity check failed for {p}: declared sha256={declared_sha!r} != computed {rebuilt.snapshot_sha256!r}"
                )
        else:
            expected_legacy_proj = _LEGACY_UNSIGNED_PUBLIC_MANIFESTS.get((declared_sha, hidden_count))
            if expected_legacy_proj is None or expected_legacy_proj != rebuilt.snapshot_sha256:
                raise ValueError(
                    f"Public snapshot integrity check failed for {p}: missing public_snapshot_sha256 for non-legacy public manifest"
                )
        if hidden_count > 0:
            return replace(
                rebuilt,
                hidden_private_anchor_count=hidden_count,
                declared_admin_snapshot_sha256=declared_sha,
            )
    else:
        if declared_sha != rebuilt.snapshot_sha256:
            raise ValueError(
                f"Snapshot integrity check failed for {p}: declared sha256={declared_sha!r} != computed {rebuilt.snapshot_sha256!r}"
            )
        if "private_anchor_count" in raw:
            actual_private = sum(e.is_private_anchor for e in entries)
            if type(raw["private_anchor_count"]) is not int or raw["private_anchor_count"] != actual_private:
                raise ValueError(
                    f"Snapshot integrity check failed for {p}: private_anchor_count={raw['private_anchor_count']!r} != {actual_private}"
                )
    return rebuilt


def _retire_entries(
    entries: Sequence[SnapshotEntry], retired_ids: Collection[str], retired_reason: Optional[str]
) -> List[SnapshotEntry]:
    ids = set(retired_ids)
    if retired_reason is not None and not ids:
        raise ValueError("retired_reason requires at least one retired task ID")
    unknown = ids - {e.task_id for e in entries}
    if unknown:
        raise ValueError(f"Unknown retired_ids: {sorted(unknown)}")
    return [
        replace(e, retired=True, retired_reason=retired_reason if retired_reason is not None else e.retired_reason)
        if e.task_id in ids else e
        for e in entries
    ]


def _scan_single_task_dir(
    sub: Path, anchor_set: Set[str]
) -> Tuple[List[SnapshotEntry], Set[str]]:
    raw = parse_json_str((sub / "task.json").read_text(encoding="utf-8"))
    fmt = raw.get("task_format")
    tr = raw.get("track", "B")
    entries: List[SnapshotEntry] = []
    matched: Set[str] = set()
    if fmt == "v2_paired_a":
        from slb.v2.track_a_paired import load_paired_a_task
        paired = load_paired_a_task(sub)
        digest = _hash_paired_a_task(paired)
        is_anc = paired.task_id in anchor_set or paired.private_anchor
        if paired.task_id in anchor_set:
            matched.add(paired.task_id)
        for part in paired.supported_parts:
            entries.append(
                SnapshotEntry(
                    task_id=paired.task_id,
                    track=part,
                    family=paired.family,
                    tier=paired.tier,
                    quadrant=paired.quadrant,
                    origin_date=paired.origin_date,
                    content_sha256=digest,
                    is_private_anchor=is_anc,
                )
            )
    elif fmt == "v2_design_kernel":
        from slb.v2.track_b_kernel import load_design_kernel_task
        dk = load_design_kernel_task(sub)
        digest = _hash_task_dir(sub)
        is_anc = dk.task_id in anchor_set or dk.private_anchor
        if dk.task_id in anchor_set:
            matched.add(dk.task_id)
        entries.append(
            SnapshotEntry(
                task_id=dk.task_id,
                track="B",
                family=dk.family,
                tier=dk.tier,
                quadrant=dk.quadrant,
                origin_date=dk.origin_date,
                content_sha256=digest,
                is_private_anchor=is_anc,
                verification_mode="v2_design_kernel",
            )
        )
    elif fmt == "v2_http_sqlite":
        from slb.v2.track_c_http import HttpServiceTaskBundle
        hs = HttpServiceTaskBundle.load(sub)
        digest = _hash_task_dir(sub)
        is_anc = hs.task_id in anchor_set or hs.private_anchor
        if hs.task_id in anchor_set:
            matched.add(hs.task_id)
        entries.append(
            SnapshotEntry(
                task_id=hs.task_id,
                track="C",
                family=hs.family,
                tier=hs.tier,
                quadrant=hs.quadrant,
                origin_date=hs.origin_date,
                content_sha256=digest,
                is_private_anchor=is_anc,
            )
        )
    elif fmt == "v2_cli_daemon":
        from slb.v2.track_c_program import ProgramServiceTaskBundle
        ps = ProgramServiceTaskBundle.load(sub)
        digest = _hash_task_dir(sub)
        is_anc = ps.task_id in anchor_set or ps.private_anchor
        if ps.task_id in anchor_set:
            matched.add(ps.task_id)
        entries.append(
            SnapshotEntry(
                task_id=ps.task_id,
                track="C",
                family=ps.family,
                tier=ps.tier,
                quadrant=ps.quadrant,
                origin_date=ps.origin_date,
                content_sha256=digest,
                is_private_anchor=is_anc,
            )
        )
    elif tr == "A2":
        from slb.track_a.a2_grader import load_a2_task
        a2 = load_a2_task(sub)
        digest = _hash_a2_task(a2)
        is_anc = a2.task_id in anchor_set
        if is_anc:
            matched.add(a2.task_id)
        entries.append(
            SnapshotEntry(
                task_id=a2.task_id,
                track="A2",
                family=a2.family,
                tier=a2.tier,
                quadrant=a2.quadrant,
                origin_date=a2.origin_date,
                content_sha256=digest,
                is_private_anchor=is_anc,
            )
        )
    else:
        raise ValueError(
            f"Unsupported legacy EFSM task format in {sub} (missing v2 task_format; "
            "legacy v1.0-v1.2 formal tasks are preserved in git tag v2027.02.0-legacy)"
        )
    return entries, matched


def build_snapshot_from_tasks_dir(
    tasks_dir: Union[str, Path],
    *,
    snapshot_version: str,
    created_date: Optional[str] = None,
    private_anchor_ids: Sequence[str] = (),
    retired_ids: Collection[str] = (),
    retired_reason: Optional[str] = None,
) -> BenchmarkSnapshot:
    """Scan a directory containing Track B/C and/or Track A2 task bundles and freeze a snapshot."""
    raw_root = Path(tasks_dir)
    if raw_root.is_symlink():
        raise ValueError(f"Refusing symlinked tasks_dir: {raw_root}")
    root = raw_root.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Tasks directory not found: {root}")

    anchor_set = set(private_anchor_ids)
    matched_anchors: Set[str] = set()
    entries: List[SnapshotEntry] = []

    task_dirs: List[Path] = []
    for sub in sorted(root.iterdir()):
        if sub.is_symlink():
            raise ValueError(f"Refusing symlinked task subdirectory inside tasks_dir: {sub}")
        meta_path = sub / "task.json"
        if not sub.is_dir() or not meta_path.is_file():
            continue
        task_dirs.append(sub)

    if len(task_dirs) <= 1:
        results = [_scan_single_task_dir(sub, anchor_set) for sub in task_dirs]
    else:
        max_workers = min(8, os.cpu_count() or 4, len(task_dirs))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            results = list(pool.map(lambda sub: _scan_single_task_dir(sub, anchor_set), task_dirs))

    for sub_entries, sub_matched in results:
        entries.extend(sub_entries)
        matched_anchors.update(sub_matched)

    unknown_anchors = sorted(anchor_set - matched_anchors)
    if unknown_anchors:
        raise ValueError(f"Unknown private_anchor_ids not found under {root}: {unknown_anchors}")
    if not entries:
        raise ValueError(f"No valid tasks found under {root}")
    return build_snapshot(
        snapshot_version=snapshot_version,
        entries=_retire_entries(entries, retired_ids, retired_reason),
        created_date=created_date,
    )


def roll_private_anchor_holdout(
    *,
    prior_anchors: Sequence[SnapshotEntry],
    candidate_pool: Sequence[SnapshotEntry],
    target_anchor_count: int,
    seed: int = 20261121,
    historical_retired_families: Collection[str] = (),
) -> Tuple[Tuple[SnapshotEntry, ...], Tuple[SnapshotEntry, ...], Tuple[SnapshotEntry, ...]]:
    """Rolling half-replacement of private holdout anchors (Proposal §5.4).

    - Groups multi-track entries of the same `task_id` atomically so one task is NEVER split across
      public/private or active/retired visibility.
    - Validates prior anchors (`is_private_anchor=True`, `retired=False`, no duplicate `(track, task_id)`).
    - Retains the newer half of prior anchor tasks (ordered by `(origin_date, task_id)` descending),
      retires the older half with `retired=True`, and fills remaining slots from `candidate_pool`
      preferring families unseen in retained, newly retired, and `historical_retired_families`.
    - Raises `ValueError` if `candidate_pool` cannot reach `target_anchor_count` (never silently under-fills).

    Returns `(new_anchors, retained_anchors, retired_anchors)`.
    """
    if (
        not isinstance(target_anchor_count, int)
        or isinstance(target_anchor_count, bool)
        or target_anchor_count < 2
        or target_anchor_count % 2 != 0
    ):
        raise ValueError("target_anchor_count must be an even int >= 2 for clean half-replacement")

    # Validate & group prior anchors by task_id atomically
    seen_prior_keys: Set[Tuple[str, str]] = set()
    prior_by_task: Dict[str, List[SnapshotEntry]] = defaultdict(list)
    for e in prior_anchors:
        key = (e.track, e.task_id)
        if key in seen_prior_keys:
            raise ValueError(f"Duplicate prior anchor entry for {key}")
        if not e.is_private_anchor:
            raise ValueError(f"prior_anchors entry {key} must have is_private_anchor=True")
        if e.retired:
            raise ValueError(f"prior_anchors entry {key} is already retired=True")
        seen_prior_keys.add(key)
        prior_by_task[e.task_id].append(e)

    # Validate & group candidate pool by task_id atomically
    seen_pool_keys: Set[Tuple[str, str]] = set()
    pool_by_task: Dict[str, List[SnapshotEntry]] = defaultdict(list)
    for e in candidate_pool:
        key = (e.track, e.task_id)
        if key in seen_pool_keys:
            raise ValueError(f"Duplicate candidate_pool entry for {key}")
        if e.retired:
            raise ValueError(f"candidate_pool entry {key} is retired=True and ineligible")
        seen_pool_keys.add(key)
        pool_by_task[e.task_id].append(e)

    prior_task_ids_ordered = sorted(
        prior_by_task.keys(),
        key=lambda tid: (max(e.origin_date for e in prior_by_task[tid]), tid),
        reverse=True,
    )

    if len(prior_task_ids_ordered) == 0:
        keep_n = 0
    elif len(prior_task_ids_ordered) == 1:
        keep_n = 1
    else:
        keep_n = min(len(prior_task_ids_ordered) // 2, target_anchor_count // 2)

    retained_tids = prior_task_ids_ordered[:keep_n]
    retired_tids = prior_task_ids_ordered[keep_n:]

    retained = tuple(
        sorted(
            (e for tid in retained_tids for e in prior_by_task[tid]),
            key=lambda e: (e.track, e.task_id),
        )
    )
    retired = tuple(
        sorted(
            (replace(e, retired=True, is_private_anchor=True) for tid in retired_tids for e in prior_by_task[tid]),
            key=lambda e: (e.track, e.task_id),
        )
    )

    used_tids = set(prior_by_task.keys())
    avoid_families: Set[str] = (
        {e.family for e in retained}
        | {e.family for e in retired}
        | set(historical_retired_families)
    )

    eligible_tids = sorted(tid for tid in pool_by_task if tid not in used_tids)
    needed_tasks = target_anchor_count - len(retained_tids)
    if len(eligible_tids) < needed_tasks:
        raise ValueError(
            f"Insufficient eligible anchor tasks in candidate_pool: need {needed_tasks}, found {len(eligible_tids)}"
        )

    rng = random.Random(seed)
    fresh_tids = [tid for tid in eligible_tids if pool_by_task[tid][0].family not in avoid_families]
    other_tids = [tid for tid in eligible_tids if pool_by_task[tid][0].family in avoid_families]
    rng.shuffle(fresh_tids)
    rng.shuffle(other_tids)

    chosen_tids: List[str] = []
    chosen_fams = set(avoid_families)

    for tid in fresh_tids:
        if len(chosen_tids) >= needed_tasks:
            break
        fam = pool_by_task[tid][0].family
        if fam not in chosen_fams:
            chosen_tids.append(tid)
            chosen_fams.add(fam)

    for tid in fresh_tids + other_tids:
        if len(chosen_tids) >= needed_tasks:
            break
        if tid not in chosen_tids:
            chosen_tids.append(tid)

    chosen_entries = [
        replace(e, is_private_anchor=True, retired=False)
        for tid in chosen_tids
        for e in pool_by_task[tid]
    ]
    new_anchors = tuple(sorted(list(retained) + chosen_entries, key=lambda e: (e.track, e.task_id)))
    return new_anchors, retained, retired


def create_snapshot_revision(
    base_snapshot: BenchmarkSnapshot,
    *,
    revised_version: str,
    updated_entries: Sequence[SnapshotEntry] = (),
    revision_notes: str,
    created_date: Optional[str] = None,
    allow_roster_change: bool = False,
    retired_ids: Collection[str] = (),
    retired_reason: Optional[str] = None,
) -> BenchmarkSnapshot:
    """Publish a parent-bound revision; explicit `retired_ids` retire all tracks of each ID."""
    if base_snapshot.hidden_private_anchor_count > 0:
        raise ValueError(
            "Cannot create snapshot revision from a public projection with hidden private anchors; "
            "load the full admin snapshot instead"
        )
    _require_canonical_str(revised_version, "revised_version")
    if revised_version == base_snapshot.snapshot_version:
        raise ValueError("revised_version must differ from base_snapshot.snapshot_version")
    if not isinstance(revision_notes, str) or not revision_notes.strip():
        raise ValueError("revision_notes must explain the reason for publishing a snapshot revision")
    if not updated_entries and not retired_ids and retired_reason is None:
        raise ValueError("updated_entries must be non-empty unless retiring task IDs in a snapshot revision")

    by_key: Dict[Tuple[str, str], SnapshotEntry] = {
        (e.track, e.task_id): e for e in base_snapshot.entries
    }
    seen_upd: Set[Tuple[str, str]] = set()

    for ue in updated_entries:
        key = (ue.track, ue.task_id)
        if key in seen_upd:
            raise ValueError(f"Duplicate update entry for {key} in create_snapshot_revision")
        seen_upd.add(key)

        prev = by_key.get(key)
        if prev is None:
            if not allow_roster_change:
                raise ValueError(
                    f"Revision attempts to add unknown entry {key}; set allow_roster_change=True explicitly"
                )
            by_key[key] = ue
            continue

        if not allow_roster_change:
            if ue.is_private_anchor != prev.is_private_anchor or ue.retired != prev.retired:
                raise ValueError(
                    f"Revision attempts to flip anchor/retired visibility for {key} without allow_roster_change=True"
                )
        by_key[key] = ue

    entries = _retire_entries(list(by_key.values()), retired_ids, retired_reason)
    sorted_entries = tuple(sorted(entries, key=lambda e: (e.track, e.task_id)))
    if [e.to_dict() for e in sorted_entries] == [e.to_dict() for e in base_snapshot.entries]:
        raise ValueError("create_snapshot_revision produced no actual changes relative to base_snapshot")

    return build_snapshot(
        snapshot_version=revised_version,
        entries=sorted_entries,
        created_date=created_date,
        parent_version=base_snapshot.snapshot_version,
        parent_snapshot_sha256=base_snapshot.snapshot_sha256,
        revision_notes=revision_notes,
    )
