#!/usr/bin/env python3
"""Export public Active scores, profiles, slices and usage from finalized runs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

from slb.profile import build_capability_profile, observe_track_a2_p2p, observe_track_b_safety_gate
from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, load_reports_from_paths, summarize_reports
from slb.snapshot import BenchmarkSnapshot, load_snapshot
from slb.stats import audit_cohort, load_cohort_from_dirs

from sync_model_costs import ROOT, USAGE_FIELDS, refresh_prices, write_json

CUTOFF = "2026-10-01"
USAGE_GROUPS = {
    "all": ("B", "C", "A1", "A2"),
    "B": ("B",),
    "C": ("C",),
    "A2": ("A1", "A2"),
}
USAGE_TOTALS = (*USAGE_FIELDS, "cache_write_tokens", "codex_unsplit_tokens")
MODEL_FAMILIES = {
    "gpt": "openai", "deepseek": "deepseek", "claude": "anthropic",
    "gemini": "google", "qwen": "qwen", "glm": "glm", "step": "stepfun",
}
ARCHIVE_ALIASES = {"step-5-global": ("step-5", "stepfun-global")}
DISPLAY_MODEL_ALIASES = {"deepseek-v4.1-flash-1017@max": ("deepseek-4.1-1017@max",)}

# Immutable v2026.12.1 Active outcomes for the 3 initial published baseline models
# (from frozen docs/pilot_report_v2026.12.1.md; their v2.2/v2.3 outcomes load from vault).
PUBLISHED_V2026_12_1_ACTIVE_OUTCOMES: dict[str, dict[str, bool]] = {
    "gpt-6.2-astra@xhigh": {
        "b21_collab_doc_sync_engine": True, "b21_db_connection_pool_lifecycle": True,
        "b21_edge_cache_revalidation_engine": True, "b21_event_time_watermark_windows": False,
        "b21_incident_escalation_router": True, "b21_meeting_room_booking_arbiter": True,
        "b21_multiplayer_room_authority": True,
        "c21_batch_job_queue_service": False, "c21_collab_task_board_service": False,
        "c21_event_webhook_relay_service": False, "c21_order_fulfillment_saga_service": True,
        "c21_schema_migration_runner_service": True, "c21_subscription_billing_service": True,
        "a21_oss_apscheduler_schedule_lease_recovery": True,
        "a21_oss_redis_async_discard_close": True, "a21_oss_tornado_httpserver_header_idle_timeout": True,
        "a21_oss_urllib3_stream_decoder_eof": True, "a21_oss_websockets_server_exit_close": True,
        "a21_oss_websockets_sync_interrupt_close": False,
    },
    "gpt-6.2-sol@xhigh": {
        "b21_collab_doc_sync_engine": True, "b21_db_connection_pool_lifecycle": True,
        "b21_edge_cache_revalidation_engine": True, "b21_event_time_watermark_windows": False,
        "b21_incident_escalation_router": True, "b21_meeting_room_booking_arbiter": True,
        "b21_multiplayer_room_authority": True,
        "c21_batch_job_queue_service": False, "c21_collab_task_board_service": False,
        "c21_event_webhook_relay_service": False, "c21_order_fulfillment_saga_service": False,
        "c21_schema_migration_runner_service": False, "c21_subscription_billing_service": False,
        "a21_oss_apscheduler_schedule_lease_recovery": False,
        "a21_oss_redis_async_discard_close": True, "a21_oss_tornado_httpserver_header_idle_timeout": True,
        "a21_oss_urllib3_stream_decoder_eof": True, "a21_oss_websockets_server_exit_close": False,
        "a21_oss_websockets_sync_interrupt_close": False,
    },
    "deepseek-v4.1-flash-1017@max": {
        "b21_collab_doc_sync_engine": False, "b21_db_connection_pool_lifecycle": False,
        "b21_edge_cache_revalidation_engine": False, "b21_event_time_watermark_windows": False,
        "b21_incident_escalation_router": False, "b21_meeting_room_booking_arbiter": False,
        "b21_multiplayer_room_authority": False,
        "c21_batch_job_queue_service": False, "c21_collab_task_board_service": True,
        "c21_event_webhook_relay_service": False, "c21_order_fulfillment_saga_service": True,
        "c21_schema_migration_runner_service": True, "c21_subscription_billing_service": True,
        "a21_oss_apscheduler_schedule_lease_recovery": False,
        "a21_oss_redis_async_discard_close": False, "a21_oss_tornado_httpserver_header_idle_timeout": False,
        "a21_oss_urllib3_stream_decoder_eof": False, "a21_oss_websockets_server_exit_close": True,
        "a21_oss_websockets_sync_interrupt_close": False,
    },
}


def load_active_outcomes(
    vault: Path,
    snapshot_path: Path,
    snapshot: BenchmarkSnapshot,
    archived_run_dirs: dict[str, Path],
) -> tuple[dict[str, dict[str, bool]], dict, str]:
    """Recover the frozen, pre-calibration cohort for a public scorecard."""
    model_dirs: dict[str, list[Path]] = {k: [path] for k, path in archived_run_dirs.items()}
    if snapshot.snapshot_version == "v2027.02.0":
        baseline_sources = {
            "gpt-6.2-astra@xhigh": [
                vault / "v2027.01.0_delta/gpt-6.2-astra",
                vault / "v2027.02.0_delta/gpt-6.2-astra",
            ],
            "gpt-6.2-sol@xhigh": [
                vault / "v2027.01.0_delta/gpt-6.2-sol",
                vault / "v2027.02.0_delta/gpt-6.2-sol",
                vault / "v2027.02.0_active_rerun/gpt-6.2-sol@xhigh-track-c",
            ],
            "deepseek-v4.1-flash-1017@max": [
                vault / "v2027.01.0_delta/deepseek-v4.1-flash-1017",
                vault / "v2027.02.0_delta/deepseek-v4.1-flash-1017",
            ],
        }
        for key, dirs in baseline_sources.items():
            if key not in model_dirs and all(d.is_dir() for d in dirs[:2]):
                model_dirs[key] = [d for d in dirs if d.is_dir()]

    # The frozen February cohort includes an inconclusive A2 in its original denominator.
    loaded, task_meta, ver = load_cohort_from_dirs(
        model_dirs, snapshot_path=snapshot_path,
        preserve_legacy_denominator=snapshot.snapshot_version == "v2027.02.0",
    )
    expected_tasks = set(task_meta)
    complete: dict[str, dict[str, bool]] = {}
    for key, outcomes in loaded.items():
        merged = dict(PUBLISHED_V2026_12_1_ACTIVE_OUTCOMES.get(key, {}))
        merged.update(outcomes)
        # Keep sol@xhigh aligned with the frozen v2027.02.0 verifier baseline on c21_batch_job_queue_service
        # (other 10 models ran under the pre-fix frozen verifier).
        if snapshot.snapshot_version == "v2027.02.0" and key == "gpt-6.2-sol@xhigh":
            merged["c21_batch_job_queue_service"] = False
        if expected_tasks.issubset(merged):
            complete[key] = {tid: bool(merged[tid]) for tid in expected_tasks}
    return complete, task_meta, ver


def build_cohort_psychometrics(
    vault: Path,
    snapshot_path: Path,
    snapshot: BenchmarkSnapshot,
    archived_run_dirs: dict[str, Path],
) -> dict | None:
    complete, task_meta, ver = load_active_outcomes(vault, snapshot_path, snapshot, archived_run_dirs)
    if len(complete) < 2:
        return None

    audit = audit_cohort(complete, task_meta, snapshot_version=ver)
    models = audit["models"]
    leader = models[0]
    leader_key = leader["model"]
    leader_model, _, leader_effort = leader_key.rpartition("@")
    pair_vs_leader = {
        row["model_b"]: row for row in audit["pairwise"] if row["model_a"] == leader_key
    }
    leader_clique = audit["significance_cliques"][0]
    ties_below = leader_clique["ties_below"]
    first_sig = leader_clique["first_significant_below"]
    passed_by_key = {row["model"]: row["passed"] for row in models}
    rank_by_key = {row["model"]: row["rank"] for row in models}

    by_model_effort: dict[str, dict] = {}
    for row in models:
        key = row["model"]
        pair = pair_vs_leader.get(key)
        entry = {
            "raschTheta": round(row["rasch_theta"], 2),
            "vsLeaderP": None if pair is None else round(pair["p_value"], 4),
            "vsLeaderPair": None if pair is None else [pair["wins_a"], pair["wins_b"]],
            "significantBelowLeader": False if pair is None else bool(pair["significant_05"]),
        }
        by_model_effort[key] = entry
        for alias in DISPLAY_MODEL_ALIASES.get(key, ()):
            by_model_effort[alias] = entry

    rel = audit["reliability"]
    kr_tr = rel["kr20_by_track"]
    corr = rel["inter_track_correlation"]
    first_sig_model = None
    if first_sig is not None:
        first_sig_model = first_sig["model"].rpartition("@")[0] or first_sig["model"]
    return {
        "models": audit["model_count"],
        "tasks": audit["task_count"],
        "leaderModel": leader_model or leader_key,
        "leaderEffort": leader_effort or "unspecified",
        "leaderPassed": leader["passed"],
        "kr20Overall": round(rel["kr20_overall"], 3) if rel["kr20_overall"] is not None else None,
        "kr20ByTrack": {
            tr: round(kr_tr[tr], 3) if kr_tr.get(tr) is not None else None
            for tr in ("B", "A", "C")
        },
        "trackCorr": {
            "BA": round(corr["A_vs_B"], 3) if corr.get("A_vs_B") is not None else None,
            "BC": round(corr["B_vs_C"], 3) if corr.get("B_vs_C") is not None else None,
            "AC": round(corr["A_vs_C"], 3) if corr.get("A_vs_C") is not None else None,
        },
        "topTieCount": 1 + len(ties_below),
        "tieBandMinPassed": min([leader["passed"], *(passed_by_key[t["model"]] for t in ties_below)]),
        "tieBandMinP": round(min(t["p_value"] for t in ties_below), 4) if ties_below else None,
        "firstSignificantBelowRank": rank_by_key[first_sig["model"]] if first_sig else None,
        "firstSignificantModel": first_sig_model,
        "firstSignificantPassed": passed_by_key[first_sig["model"]] if first_sig else None,
        "firstSignificantP": round(first_sig["p_value"], 4) if first_sig else None,
        "byModelEffort": by_model_effort,
    }


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def model_family(model: str) -> str | None:
    prefix = re.sub(r"[0-9.]+$", "", model.split("-", 1)[0])
    return MODEL_FAMILIES.get(prefix)


def summarize_usage(reports: list[dict], roster: set[tuple[str, str]]) -> dict:
    records = {}
    for report in reports:
        key = report["track"], report["task_id"]
        usage = (report.get("runner_meta") or {}).get("token_usage")
        if not usage:
            continue
        if all(type(usage.get(k)) is int and usage[k] >= 0 for k in USAGE_FIELDS):
            writes = usage.get("cache_write_tokens", 0)
            if type(writes) is not int or not 0 <= writes <= usage["input_tokens"]:
                raise ValueError(f"invalid cache write count for {key}")
            record = {k: usage[k] for k in USAGE_FIELDS}
            record["cache_write_tokens"] = writes
        elif type(usage.get("total_tokens")) is int and usage["total_tokens"] >= 0:
            record = {"codex_unsplit_tokens": usage["total_tokens"]}
        else:
            continue
        if key in records and records[key] != record:
            raise ValueError(f"conflicting usage across profiles for {key}")
        records[key] = record
    groups = {}
    for group, tracks in USAGE_GROUPS.items():
        rows = [records[key] for key in sorted(roster) if key[0] in tracks and key in records]
        groups[group] = {
            "covered": len(rows),
            "total": sum(track in tracks for track, _ in roster),
            **{field: sum(row.get(field, 0) for row in rows) for field in USAGE_TOTALS},
        }
    return groups


def comparison_metrics(reports: list[dict], delta: BenchmarkSnapshot) -> dict:
    roster = {(entry.track, entry.task_id) for entry in delta.active_entries()}
    selected = [report for report in reports if (report["track"], report["task_id"]) in roster]
    if not selected:
        raise ValueError("no reports for the common comparison subset")
    # Historical offline C regrades attest grading isolation alone. Keep the
    # mixed host-run comparison non-official without rewriting those reports.
    selected = [{**report, "official_eligible": False} for report in selected]
    summary = summarize_reports(
        selected, snapshot=delta, require_content_digest=True,
        track_a_joint=True, track_c_joint_profiles=DEFAULT_TRACK_C_JOINT_PROFILES,
    )
    passed = sum(summary["tracks"][track]["full_snapshot"]["verdict_counts"]["PASS"] for track in ("B", "C", "A"))
    safety, p2p = [], []
    for report in selected:
        if report["track"] == "B":
            obs = observe_track_b_safety_gate(report)
            if obs is not None:
                safety.append(obs)
        if report["track"] == "A2":
            obs = observe_track_a2_p2p(report)
            if obs is not None:
                p2p.append(obs)
    wall = summary["resource_usage"]["wall_seconds"]
    tokens = summarize_usage(selected, roster)["all"]
    net_tokens = tokens["input_tokens"] + tokens["output_tokens"] + tokens["codex_unsplit_tokens"]
    return {
        "safetyPassed": sum(safety), "safetyTotal": len(safety),
        "p2pPassed": sum(p2p), "p2pTotal": len(p2p),
        "passed": passed, "wallSeconds": wall["total"] if wall["reported_items"] == len(roster) else None,
        "tokenItems": tokens["covered"], "totalItems": len(roster),
        "totalTokens": net_tokens if tokens["covered"] else None,
    }


def export_run(run: Path, snapshot_path: Path, snapshot: BenchmarkSnapshot, delta: BenchmarkSnapshot | None) -> tuple[dict, list[dict]]:
    manifest = read_json(run / "summary.json")
    model = manifest["model"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", model):
        raise ValueError("invalid model identifier")
    if manifest.get("snapshot_sha256") != snapshot.snapshot_sha256:
        raise ValueError("run belongs to a different snapshot")
    family = model_family(model)
    if family is None:
        raise ValueError("model family is unknown")
    harness = manifest["harness"]
    config = (manifest.get("contestant") or {}).get("config") or {}
    effort = manifest.get("reasoning_effort") or config.get("reasoning_effort") or config.get("effort") or "unspecified"
    if not all(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._-]+", value) for value in (harness, effort)):
        raise ValueError("expected public harness and effort identifiers")
    alias = ARCHIVE_ALIASES.get(run.name)
    identity_matches = (
        (model, manifest.get("provider")) == alias if alias else run.name in (model, f"{model}@{effort}")
    )
    if not identity_matches:
        raise ValueError("model or effort disagrees with archive directory")

    roster = {(entry.track, entry.task_id) for entry in snapshot.active_entries()}
    report_set = manifest.get("report_set")
    if report_set is None:
        report_dirs = sorted(run.glob("items/*/*/reports"))
        if (run / "reports").is_dir():
            report_dirs.append(run / "reports")
    else:
        if not isinstance(report_set, str) or not report_set or Path(report_set).is_absolute():
            raise ValueError("report_set must be a relative archive directory")
        selected = (run / report_set).resolve()
        if selected == run.resolve() or not selected.is_relative_to(run.resolve()) or not selected.is_dir():
            raise ValueError("report_set must be a directory within the model archive")
        report_dirs = [selected]
    reports = load_reports_from_paths(report_dirs)
    if any((report["track"], report["task_id"]) not in roster for report in reports):
        raise ValueError("archive contains reports outside the public Active roster")
    if any((report.get("runner_meta") or {}).get("contestant_model") != model for report in reports):
        raise ValueError("report model provenance disagrees with the run")
    isolation = manifest.get("runner_isolation_mode") or (manifest.get("runner_stats") or {}).get("runner_isolation_mode")
    local_host = isolation == "local_host_runner" or any(
        (report.get("runner_meta") or {}).get("runner_isolation_mode") == "local_host_runner"
        for report in reports
    )
    summary = summarize_reports(
        reports, snapshot=snapshot, require_content_digest=True, knowledge_cutoff=CUTOFF,
        track_a_joint=True, track_c_joint_profiles=DEFAULT_TRACK_C_JOINT_PROFILES,
    )
    profile = build_capability_profile(
        report_dirs, snapshot_path=snapshot_path, knowledge_cutoff=CUTOFF,
        preserve_legacy_denominator=snapshot.snapshot_version == "v2027.02.0",
    )
    rows = [task for track in ("B", "C", "A") for group in summary["tracks"][track]["families"] for task in group["tasks"]]
    if {key: profile["overall"][key] for key in ("passed", "total")} != {
        "passed": sum(row["verdict"] == "PASS" for row in rows), "total": len(rows),
    }:
        raise ValueError("profile and ranked results disagree")
    delta_ids = {entry.task_id for entry in delta.active_entries()} if delta else set()
    delta_rows = [row for row in rows if row["task_id"] in delta_ids]
    usages = summarize_usage(reports, roster)
    gates = [
        sum(gate.get("checks_run", 0) > 0 for gate in ((report.get("stats") or {}).get("gates") or {}).values())
        for report in reports if report["track"] == "B"
    ]
    reliability = profile["capability_profile"]["code_reliability"]
    reliability["a2_inconclusive"] = sum(
        report["track"] == "A2" and report["verdict"] == "INCONCLUSIVE" for report in reports
    )
    return {
        "model": run.name if alias else model,
        "family": family,
        "harness": harness,
        "effort": effort,
        "isolation": "local_host_runner" if local_host else "trusted_local_subprocess",
        "officialEligible": False,
        "averageGateDepth": sum(gates) / len(gates),
        "overall": profile["overall"],
        "axes": profile["capability_profile"],
        "slices": profile["sub_leaderboards"],
        "delta": {"passed": sum(row["verdict"] == "PASS" for row in delta_rows), "total": len(delta_rows)},
        "usage": usages,
    }, reports


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--vault", type=Path, default=ROOT.parent / "bench-eval-vault")
    parser.add_argument("--snapshot", type=Path, default=ROOT / "examples/snapshots/v2027.02.0.public.json")
    args = parser.parse_args()
    snapshot = load_snapshot(args.snapshot)
    if read_json(args.snapshot).get("view") != "public" or any(entry.is_private_anchor for entry in snapshot.entries):
        parser.error("a public snapshot is required")
    version = snapshot.snapshot_version
    delta_path = args.snapshot.with_name(f"{version}_delta.public.json")
    delta = load_snapshot(delta_path) if delta_path.exists() else None

    models = {}
    comparison = {}
    previous_prices = {}
    previous_psychometrics = None
    if args.out.is_file():
        previous = read_json(args.out)
        if previous.get("snapshotSha256") == snapshot.snapshot_sha256:
            models = previous["models"]
            comparison = previous.get("comparison", {})
            previous_prices = previous.get("prices", {})
            previous_psychometrics = previous.get("psychometrics")
    if delta:
        for reports_dir in sorted((args.vault / f"{version}_delta").glob("*/reports")):
            model = reports_dir.parent.name
            if model_family(model) is None:
                continue
            try:
                comparison[model] = comparison_metrics(load_reports_from_paths([reports_dir]), delta)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                print(f"Comparison results for {model}: {exc}", file=sys.stderr)
    archive = args.vault / f"{version}_active"
    archived_run_dirs: dict[str, Path] = {}
    for manifest in sorted(archive.glob("*/summary.json")):
        try:
            model = manifest.parent.name
            exported, reports = export_run(manifest.parent, args.snapshot, snapshot, delta)
            metrics = comparison_metrics(reports, delta) if delta else None
            models[model] = exported
            archived_run_dirs[f"{exported['model']}@{exported['effort']}"] = manifest.parent
            if metrics is not None:
                comparison[model] = metrics
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"Active results for {manifest.parent.name}: {exc}", file=sys.stderr)
    psychometrics = build_cohort_psychometrics(args.vault, args.snapshot, snapshot, archived_run_dirs)
    if psychometrics is None:
        psychometrics = previous_psychometrics
    prices = refresh_prices(previous_prices, (run.get("model", key) for key, run in models.items()), reuse_recent=True)
    write_json(args.out, {
        "snapshotSha256": snapshot.snapshot_sha256,
        "models": models,
        "comparison": comparison,
        "prices": prices,
        "psychometrics": psychometrics,
    })
    print(f"Active results: {len(models)} archived model(s)")


if __name__ == "__main__":
    main()
