"""CLI entry point for StateLogic-Bench: `slb export`, `slb grade`, `slb run`,
`slb summarize`, `slb profile`, `slb audit-stats`, `slb verify-a-gt`, and `slb snapshot`."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from slb.sandbox import ContestantSandboxConfig, SandboxConfig

_TRACK_CHOICES = ("B", "C", "A1", "A2")
_PROFILE_CHOICES = ("functional", "concurrent", "crash_recovery")


def _is_finite_pos(val: float) -> bool:
    return math.isfinite(val) and val > 0


def _read_bounded_json_strict(path: Path) -> Dict[str, Any]:
    from slb.core import MAX_IR_FILE_BYTES, parse_json_str

    st = path.stat()
    if st.st_size > MAX_IR_FILE_BYTES:
        raise ValueError(f"JSON file {path} ({st.st_size} bytes) exceeds MAX_IR_FILE_BYTES={MAX_IR_FILE_BYTES}")
    raw = path.read_text(encoding="utf-8")
    obj = parse_json_str(raw)
    if not isinstance(obj, dict):
        raise ValueError(f"JSON file {path} top-level value must be an object")
    return obj


def _read_task_kind(task_dir: Path) -> Tuple[Optional[str], str]:
    """Read the format and track from strict task metadata."""
    from slb.runner import _read_task_format

    data = _read_bounded_json_strict(task_dir / "task.json")
    task_format = _read_task_format(data)
    track = data.get("track", "B")
    if not isinstance(track, str) or not track:
        raise ValueError(f"Invalid track field in {task_dir / 'task.json'}: {track!r}")
    return task_format, track


def _cmd_export(args: argparse.Namespace) -> int:
    from slb.runner import _V2_HTTP_SQLITE, _V2_PAIRED_A, _V2_TRACKS, _export_v2_task, _load_v2_task
    from slb.track_a.a2_grader import export_a2_task, load_a2_task

    task_path = Path(args.task)
    out_path = Path(args.out)
    lang = args.lang or "python"
    single = (task_path / "task.json").is_file()
    if single:
        task_dirs = [task_path]
    elif task_path.is_dir():
        task_dirs = sorted(sub for sub in task_path.iterdir() if sub.is_dir() and (sub / "task.json").is_file())
    else:
        raise FileNotFoundError(f"Task path does not exist: {task_path}")

    targets: List[Tuple[Path, Optional[str], str, str]] = []  # directory, format, ID, track
    skipped_paired = False
    paired_hint = "--track A1 or --track A2 is required to export a paired Track A task"
    for tdir in task_dirs:
        task_format, default_track = _read_task_kind(tdir)
        if task_format is not None:
            tracks = _V2_TRACKS[task_format]
            if args.track is not None and args.track not in tracks:
                if single:
                    raise ValueError(f"Task {tdir.name!r} ({task_format}) cannot export as track {args.track!r}")
                continue
            if task_format == _V2_PAIRED_A and args.track is None:
                if single:
                    raise ValueError(paired_hint)
                skipped_paired = True
                continue
            if task_format == _V2_HTTP_SQLITE and lang != "python":
                raise ValueError("HTTP Track C v2 exports support only --lang python")
            bundle = _load_v2_task(tdir, task_format)
            if getattr(bundle, "private_anchor", False):
                raise ValueError(f"Cannot export private anchor {bundle.task_id!r}")
            targets.append((tdir, task_format, bundle.task_id, args.track or tracks[0]))
        elif default_track == "A2":
            if args.track not in (None, "A2"):
                if single:
                    raise ValueError(f"Task {tdir.name!r} is Track A2; cannot export as track {args.track!r}")
                continue
            targets.append((tdir, None, load_a2_task(tdir).task_id, "A2"))
        else:
            if not single and args.track in ("A1", "A2"):
                continue
            raise ValueError(
                f"Unsupported legacy EFSM task {tdir} (archived in git tag v2027.02.0-legacy)"
            )
    if not targets:
        raise ValueError(paired_hint if skipped_paired else f"No matching tasks (with task.json) found under {task_path}")

    # Preflight all targets before writing, including collisions between formats.
    if out_path.is_symlink() and any(fmt is not None for _, fmt, _, _ in targets):
        raise ValueError(f"Refusing symlinked export root {out_path}")
    out_root = out_path.resolve()
    planned_ids: set[str] = set()
    for tdir, _, tid, _ in targets:
        if tid in planned_ids:
            raise ValueError(f"Duplicate task_id {tid!r} in batch export")
        planned_ids.add(tid)
        dest = out_root / tid
        if dest.is_symlink():
            raise ValueError(f"Refusing symlinked export destination {dest}")
        source = tdir.resolve()
        if dest.is_relative_to(source) or source.is_relative_to(dest):
            raise ValueError(f"Export destination {dest} overlaps private source task {source}")
        if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
            raise FileExistsError(f"Export destination {dest} must be an empty directory")

    manifests: List[Dict[str, Any]] = []
    for tdir, task_format, tid, track in targets:
        if task_format is not None:
            manifests.append(_export_v2_task(tdir, out_path, task_format, tid, track))
        else:
            manifests.append(export_a2_task(tdir, out_path))

    if skipped_paired:
        print(f"Note: paired Track A tasks were skipped; {paired_hint}", file=sys.stderr)
    payload = manifests[0] if len(manifests) == 1 else {"exported": manifests}
    print(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False))
    return 0


def _emit_grade_report(args: argparse.Namespace, report: Dict[str, Any]) -> int:
    rendered = json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return int(args.fail_on_non_pass and report["verdict"] != "PASS")


def _grade_v2(
    args: argparse.Namespace,
    task_dir: Path,
    task_format: str,
    sandbox: SandboxConfig,
) -> Dict[str, Any]:
    from slb.runner import _V2_CLI_DAEMON, _V2_DESIGN_KERNEL, _V2_HTTP_SQLITE, _V2_PAIRED_A, _V2_TRACKS
    from slb.snapshot import compute_task_content_sha256
    from slb.track_a.a2_grader import A2Budget
    from slb.v2.track_a_paired import grade_paired_a1, grade_paired_a2, load_paired_a_task
    from slb.v2.track_b_kernel import grade_design_kernel_task
    from slb.v2.track_c_http import grade_http_service_task
    from slb.v2.track_c_program import grade_program_service_task

    tracks = _V2_TRACKS[task_format]
    if task_format == _V2_PAIRED_A and args.track is None:
        raise ValueError("--track A1 or --track A2 is required to grade a paired Track A task")
    track = args.track or tracks[0]
    if track not in tracks:
        raise ValueError(f"Task {task_dir.name!r} ({task_format}) cannot grade as --track {track}")
    if args.profile is not None and task_format not in (_V2_HTTP_SQLITE, _V2_CLI_DAEMON):
        raise ValueError(f"Option --profile cannot be used with {task_format}")
    paired_bundle = load_paired_a_task(task_dir) if task_format == _V2_PAIRED_A else None
    is_exec_repro_a1 = paired_bundle is not None and track == "A1" and paired_bundle.a1.mode == "exec_repro"
    if is_exec_repro_a1 and args.sandbox is None:
        raise ValueError(
            "Track A1 exec_repro executes candidate test code and requires explicit "
            "--sandbox docker (recommended) or --sandbox local (trusted host opt-in)"
        )
    if track == "A1" and not is_exec_repro_a1 and (sandbox.mode != "local" or args.docker_image is not None):
        raise ValueError(f"--sandbox docker/--docker-image are not supported with {task_format} Track {track}")
    if track == "A1" and not is_exec_repro_a1 and args.max_wall_seconds is not None:
        raise ValueError("--max-wall-seconds is not supported with Track A1")
    profile = args.profile or "functional"
    if args.candidate is None:
        raise ValueError(f"Track {track} grade requires --candidate")
    candidate = Path(args.candidate)

    digest = compute_task_content_sha256(task_dir)
    if task_format == _V2_DESIGN_KERNEL:
        report = grade_design_kernel_task(task_dir, candidate, max_wall_seconds=args.max_wall_seconds, sandbox=sandbox)
    elif task_format == _V2_HTTP_SQLITE:
        report = grade_http_service_task(
            task_dir, candidate, profile=profile, max_wall_seconds=args.max_wall_seconds, sandbox=sandbox
        )
    elif task_format == _V2_CLI_DAEMON:
        report = grade_program_service_task(
            task_dir, candidate, profile=profile, max_wall_seconds=args.max_wall_seconds, sandbox=sandbox
        )
    elif track == "A1":
        budget = None
        if args.max_wall_seconds is not None and paired_bundle is not None:
            budget = A2Budget(
                test_deadline_seconds=paired_bundle.a2.budget.test_deadline_seconds,
                max_wall_seconds=args.max_wall_seconds,
            )
        report = grade_paired_a1(task_dir, candidate, sandbox=sandbox, budget=budget)
    else:
        budget = None
        if args.max_wall_seconds is not None and paired_bundle is not None:
            budget = A2Budget(
                test_deadline_seconds=paired_bundle.a2.budget.test_deadline_seconds,
                max_wall_seconds=args.max_wall_seconds,
            )
        report = grade_paired_a2(task_dir, candidate, sandbox=sandbox, budget=budget)
    if report.get("content_sha256", digest) != digest or compute_task_content_sha256(task_dir) != digest:
        raise ValueError(f"Task content_sha256 changed while grading {task_dir}")
    return {**report, "task_format": task_format, "content_sha256": digest}


def _cmd_grade(args: argparse.Namespace) -> int:
    from slb.track_a.a2_grader import A2Budget, grade_a2_patch, load_a2_task

    if args.max_wall_seconds is not None and not _is_finite_pos(args.max_wall_seconds):
        print("Error: --max-wall-seconds must be a finite number > 0", file=sys.stderr)
        return 2

    task_dir = Path(args.task)
    task_format, default_track = _read_task_kind(task_dir)
    is_a2 = task_format is None and default_track == "A2"

    sandbox_mode = getattr(args, "sandbox", None) or "local"
    default_docker_image = "slb-multilang:2027" if task_format is not None else "python:3.12-slim"
    docker_image = getattr(args, "docker_image", None) or default_docker_image
    sandbox_cfg = SandboxConfig(mode=sandbox_mode, image=docker_image)

    if task_format is not None:
        return _emit_grade_report(args, _grade_v2(args, task_dir, task_format, sandbox_cfg))

    if is_a2 or args.track == "A2":
        if is_a2 and args.track in ("B", "C", "A1"):
            print(
                f"Error: task {task_dir.name!r} is Track A2; cannot grade as --track {args.track}",
                file=sys.stderr,
            )
            return 2
        if not is_a2 and args.track == "A2":
            print(f"Error: task {task_dir.name!r} is not a Track A2 task", file=sys.stderr)
            return 2
        if args.profile is not None:
            print("Error: option --profile cannot be used with Track A2", file=sys.stderr)
            return 2
        if args.candidate is None:
            print("Error: Track A2 grade requires --candidate <patch_file>", file=sys.stderr)
            return 2
        a2_bundle = load_a2_task(task_dir)
        a2_budget_override: Optional[A2Budget] = None
        if args.max_wall_seconds is not None:
            a2_budget_override = A2Budget(
                test_deadline_seconds=a2_bundle.budget.test_deadline_seconds,
                max_wall_seconds=args.max_wall_seconds,
            )
        result = grade_a2_patch(
            task_dir,
            args.candidate,
            budget_override=a2_budget_override,
            sandbox=sandbox_cfg,
        )
        return _emit_grade_report(args, result)

    raise ValueError(
        f"Unsupported legacy EFSM task {task_dir} (archived in git tag v2027.02.0-legacy)"
    )


def _load_expected_roster(
    tasks_dir: Path, tracks_filter: Optional[Sequence[str]] = None
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    from slb.runner import _V2_TRACKS, _load_v2_task
    from slb.snapshot import compute_task_content_sha256
    from slb.track_a.a2_grader import load_a2_task

    roster: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def _add_entry(track: str, task_id: str, entry: Dict[str, Any]) -> None:
        key = (track, task_id)
        if key in roster:
            raise ValueError(f"Duplicate task in roster: {key}")
        roster[key] = entry

    root = tasks_dir.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Tasks directory not found: {root}")
    for sub in sorted(root.iterdir()):
        if sub.is_dir() and (sub / "task.json").is_file():
            task_format, default_track = _read_task_kind(sub)
            if task_format is not None:
                tracks = [tr for tr in _V2_TRACKS[task_format] if not tracks_filter or tr in tracks_filter]
                if not tracks:
                    continue
                bundle_v2 = _load_v2_task(sub, task_format)
                if getattr(bundle_v2, "private_anchor", False):
                    continue
                entry_v2 = {
                    "family": bundle_v2.family,
                    "origin_date": bundle_v2.origin_date,
                    "quadrant": bundle_v2.quadrant,
                    "tier": bundle_v2.tier,
                    "content_sha256": compute_task_content_sha256(sub),
                    "task_format": task_format,
                }
                for tr in tracks:
                    entry = dict(entry_v2)
                    if tr == "A2":
                        entry["f2p_total"] = len(bundle_v2.a2.f2p_tests)
                        entry["p2p_total"] = len(bundle_v2.a2.p2p_tests)
                    _add_entry(tr, bundle_v2.task_id, entry)
            elif default_track == "A2":
                if tracks_filter and "A2" not in tracks_filter:
                    continue
                a2 = load_a2_task(sub)
                _add_entry("A2", a2.task_id, {
                    "family": a2.family,
                    "origin_date": a2.origin_date,
                    "quadrant": a2.quadrant,
                    "tier": a2.tier,
                    "f2p_total": len(a2.f2p_tests),
                    "p2p_total": len(a2.p2p_tests),
                })
            else:
                if tracks_filter and not (set(tracks_filter) & {"B", "C"}):
                    continue
                raise ValueError(
                    f"Unsupported legacy EFSM task {sub} (archived in git tag v2027.02.0-legacy)"
                )
    if not roster:
        raise ValueError(f"No valid tasks found under {root}")
    return roster


def _cmd_summarize(args: argparse.Namespace) -> int:
    from slb.runner import render_leaderboards_markdown
    from slb.scoring import DEFAULT_TRACK_C_JOINT_PROFILES, load_reports_from_paths, summarize_reports
    from slb.snapshot import load_snapshot

    if args.snapshot and args.tasks_dir:
        print("Error: specify at most one of --snapshot or --tasks-dir", file=sys.stderr)
        return 2
    if args.track_c_joint and args.track_c_joint_profiles:
        print("Error: specify at most one of --track-c-joint or --track-c-joint-profiles", file=sys.stderr)
        return 2
    joint_profiles = (
        DEFAULT_TRACK_C_JOINT_PROFILES
        if args.track_c_joint
        else (tuple(args.track_c_joint_profiles) if args.track_c_joint_profiles else None)
    )
    reports = load_reports_from_paths(args.reports)
    roster = None
    snap = load_snapshot(args.snapshot) if args.snapshot else None
    if args.tasks_dir:
        tracks_filter = args.tracks or sorted(
            {r.get("track") for r in reports if isinstance(r.get("track"), str)}
        )
        roster = _load_expected_roster(Path(args.tasks_dir), tracks_filter=tracks_filter or None)
    summary = summarize_reports(
        reports,
        knowledge_cutoff=args.knowledge_cutoff,
        model=args.model,
        harness=args.harness,
        snapshot_version=args.snapshot_version,
        snapshot=snap,
        tracks_filter=args.tracks,
        include_retired=args.include_retired,
        require_official=args.require_official,
        expected_roster=roster,
        require_content_digest=args.require_content_digest,
        track_c_joint_profiles=joint_profiles,
        track_a_joint=args.track_a_joint,
    )
    rendered = (
        render_leaderboards_markdown(summary).rstrip("\n")
        if args.format == "markdown"
        else json.dumps(summary, indent=2, ensure_ascii=False, allow_nan=False)
    )
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


def _cmd_verify_a_gt(args: argparse.Namespace) -> int:
    from slb.v2.track_a_paired import verify_paired_a_ground_truth

    sandbox = SandboxConfig(mode=args.sandbox, image=args.docker_image)
    result = verify_paired_a_ground_truth(Path(args.task), a2_sandbox=sandbox)
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    return 0 if result["verified"] is True else 1


def _guard_output_file(out_p: Path, *, in_p: Optional[Path] = None, force: bool = False) -> None:
    if out_p.is_symlink():
        raise ValueError(f"Refusing to write to symlinked output path {out_p}")
    resolved_out = out_p.resolve()
    if in_p is not None and resolved_out == in_p.resolve():
        raise ValueError(f"Output path {out_p} must not equal input path {in_p}")
    if resolved_out.exists() and not force:
        raise FileExistsError(f"Output file already exists: {out_p} (pass --force to overwrite)")


def _cmd_snapshot(args: argparse.Namespace) -> int:
    from slb.snapshot import build_snapshot_from_tasks_dir

    if args.out:
        _guard_output_file(Path(args.out), force=args.force)
    if args.public_out:
        _guard_output_file(Path(args.public_out), force=args.force)
    snap = build_snapshot_from_tasks_dir(
        args.tasks_dir,
        snapshot_version=args.version,
        created_date=args.created_date,
        private_anchor_ids=args.private_anchors or (),
        retired_ids=args.retire_id or (),
        retired_reason=args.retired_reason,
    )
    payload = snap.public_view() if args.public else snap.to_dict()
    rendered = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(rendered + "\n", encoding="utf-8")
    if args.public_out:
        pub_p = Path(args.public_out)
        pub_p.parent.mkdir(parents=True, exist_ok=True)
        pub_p.write_text(
            json.dumps(snap.public_view(), indent=2, ensure_ascii=False, allow_nan=False) + "\n",
            encoding="utf-8",
        )
    print(rendered)
    return 0


def __getattr__(name: str) -> Any:
    if name == "run_benchmark_suite":
        from slb.runner import run_benchmark_suite

        return run_benchmark_suite
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _cmd_run(args: argparse.Namespace) -> int:
    from slb.runner import ContestantSpec, SuiteRunConfig

    run_suite = globals().get("run_benchmark_suite")
    if run_suite is None:
        from slb.runner import run_benchmark_suite as run_suite

    try:
        parsed_cmd = json.loads(args.contestant_cmd)
    except json.JSONDecodeError as exc:
        print(f"Error: --contestant-cmd must be a JSON array of strings: {exc}", file=sys.stderr)
        return 2
    if not isinstance(parsed_cmd, list) or not parsed_cmd or not all(isinstance(x, str) and x for x in parsed_cmd):
        print("Error: --contestant-cmd must be a non-empty JSON array of strings", file=sys.stderr)
        return 2

    cfg_obj: Dict[str, Any] = {}
    if args.contestant_config is not None:
        try:
            raw_cfg = json.loads(args.contestant_config)
        except json.JSONDecodeError as exc:
            print(f"Error: --contestant-config must be a JSON object: {exc}", file=sys.stderr)
            return 2
        if not isinstance(raw_cfg, dict):
            print("Error: --contestant-config must be a JSON object", file=sys.stderr)
            return 2
        cfg_obj = raw_cfg

    if args.timeout_seconds is not None and not _is_finite_pos(args.timeout_seconds):
        print("Error: --timeout-seconds must be a finite number > 0", file=sys.stderr)
        return 2

    contestant = ContestantSpec(
        command_template=tuple(parsed_cmd),
        model=args.model,
        harness=args.harness,
        version=args.harness_version,
        config=cfg_obj,
        knowledge_cutoff=args.knowledge_cutoff,
    )
    sandbox_mode = args.sandbox or "local"
    sandbox_cfg = SandboxConfig(
        mode=sandbox_mode,
        image=args.docker_image or "slb-multilang:2027",
    )
    parsed_mounts: List[Tuple[Path, str]] = []
    for raw_m in args.contestant_mount or ():
        if ":" not in raw_m:
            print(f"Error: --contestant-mount must be HOST_PATH:CONTAINER_PATH, got {raw_m!r}", file=sys.stderr)
            return 2
        host_part, dst_part = raw_m.rsplit(":", 1)
        if not host_part or not dst_part:
            print(f"Error: invalid --contestant-mount {raw_m!r}", file=sys.stderr)
            return 2
        parsed_mounts.append((Path(host_part), dst_part))
    contestant_sandbox_cfg = ContestantSandboxConfig(
        mode=args.contestant_sandbox,
        image=args.contestant_docker_image or "slb-contestant:2027",
        network_mode=args.contestant_network,
        env_passthrough=tuple(args.contestant_env or ()),
        extra_ro_mounts=tuple(parsed_mounts),
    )
    run_cfg = SuiteRunConfig(
        tasks_dir=Path(args.tasks_dir),
        out_dir=Path(args.out),
        tracks=tuple(args.tracks),
        track_c_profile=args.profile,
        track_c_lang=args.lang,
        track_c_joint=args.track_c_joint,
        track_a_joint=args.track_a_joint,
        snapshot_path=Path(args.snapshot) if args.snapshot else None,
        include_task_ids=tuple(args.tasks) if args.tasks else None,
        exclude_task_ids=tuple(args.exclude_tasks or ()),
        include_private_anchors=bool(args.include_private_anchors),
        include_retired=args.include_retired,
        contestant_timeout_seconds=args.timeout_seconds,
        retry_infra=bool(args.retry_infra),
        force_rerun=bool(args.force_rerun),
        sandbox=sandbox_cfg,
        sandbox_explicit=args.sandbox is not None,
        contestant_sandbox=contestant_sandbox_cfg,
        require_official=bool(args.require_official),
        keep_exports=not bool(args.no_keep_exports),
        cache_from_dirs=tuple(Path(p) for p in (args.cache_from or ())),
        dry_run=bool(args.dry_run),
    )

    def _progress(msg: str) -> None:
        if not args.quiet:
            print(msg, file=sys.stderr, flush=True)

    try:
        summary = run_suite(contestant, run_cfg, progress_callback=_progress)
    except KeyboardInterrupt:
        print("Interrupted: unfinished item was not recorded; completed reports are preserved.", file=sys.stderr)
        return 130
    print(json.dumps(summary, indent=2, ensure_ascii=False, allow_nan=False))
    return 0


def _cmd_profile(args: argparse.Namespace) -> int:
    from slb.profile import build_capability_profile

    payload = build_capability_profile(
        [Path(p) for p in args.reports_dir],
        snapshot_path=Path(args.snapshot) if args.snapshot else None,
        knowledge_cutoff=args.knowledge_cutoff,
        include_retired=bool(args.include_retired),
    )
    rendered = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


def _cmd_audit_stats(args: argparse.Namespace) -> int:
    from slb.stats import audit_cohort, format_cohort_audit_markdown, load_cohort_from_dirs

    model_dirs: Dict[str, List[Path]] = {}
    if args.vault_active_dir:
        base = Path(args.vault_active_dir)
        for manifest in sorted(base.glob("*/summary.json")):
            run_dir = manifest.parent
            if run_dir.name.startswith("."):
                continue
            model_dirs[run_dir.name] = [run_dir]
    for spec in args.model or []:
        if "=" not in spec:
            raise ValueError(f"--model must be formatted as NAME=DIR[,DIR2...], got {spec!r}")
        name, raw_paths = spec.split("=", 1)
        name = name.strip()
        paths = [Path(p.strip()) for p in raw_paths.split(",") if p.strip()]
        if not name or not paths:
            raise ValueError(f"Invalid --model specification {spec!r}")
        model_dirs.setdefault(name, []).extend(paths)

    if len(model_dirs) < 2:
        raise ValueError("Provide at least 2 models via --vault-active-dir and/or repeatable --model NAME=DIR")

    outcomes, task_meta, snap_ver = load_cohort_from_dirs(
        model_dirs,
        snapshot_path=Path(args.snapshot),
        include_retired=bool(args.include_retired),
    )
    if args.vault_active_dir and not args.model:
        expected_n = len(task_meta)
        outcomes = {m: v for m, v in outcomes.items() if len(v) == expected_n}

    payload = audit_cohort(
        outcomes,
        task_meta,
        n_boot=int(args.bootstrap_samples),
        seed=int(args.seed),
        snapshot_version=snap_ver,
    )
    rendered = (
        format_cohort_audit_markdown(payload)
        if args.format == "markdown"
        else json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="slb",
        description="StateLogic-Bench (SLB) decoupled task exporter, black-box grader, and report summarizer",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_exp = sub.add_parser("export", help="Export public contestant task package(s)")
    p_exp.add_argument("--task", required=True, help="Path to a task directory or tasks root directory")
    p_exp.add_argument("--out", required=True, help="Destination output directory for exported package(s)")
    p_exp.add_argument(
        "--track",
        choices=_TRACK_CHOICES,
        default=None,
        help="Track package to export (required for paired Track A)",
    )
    p_exp.add_argument(
        "--lang",
        choices=["python", "node", "go"],
        default="python",
        help="(Track C) Candidate starter language (default: python)",
    )
    p_exp.set_defaults(func=_cmd_export)

    p_grade = sub.add_parser("grade", help="Grade a Track B, C, A1, or A2 candidate against a task")
    p_grade.add_argument("--task", required=True, help="Path to the task directory")
    p_grade.add_argument(
        "--track",
        choices=_TRACK_CHOICES,
        default=None,
        help="Track to grade (defaults to the task track; required for paired Track A)",
    )
    p_grade.add_argument(
        "--profile",
        choices=_PROFILE_CHOICES,
        default=None,
        help="(Track C) Verification profile (default: functional)",
    )
    p_grade.add_argument(
        "--candidate",
        default=None,
        help="Path to candidate artifact: Python/TS/Go/Rust implementation, workspace dir, A1 JSON, or A2 patch",
    )
    p_grade.add_argument("--out", default=None, help="Optional path to write JSON grading report")
    p_grade.add_argument(
        "--max-wall-seconds", type=float, default=None, help="Override checker total wall-clock limit"
    )
    p_grade.add_argument(
        "--sandbox",
        choices=["local", "docker"],
        default=None,
        help="Isolation backend: 'local' (trusted subprocess) or 'docker' (hardened networkless container; explicit flag required for exec_repro Track A1)",
    )
    p_grade.add_argument(
        "--docker-image",
        default=None,
        help="(With --sandbox docker) Container image reference (default: slb-multilang:2027 for v2/v3 tasks)",
    )
    p_grade.add_argument(
        "--fail-on-non-pass",
        action="store_true",
        help="Return exit code 1 if verdict is not PASS",
    )
    p_grade.set_defaults(func=_cmd_grade)

    p_run = sub.add_parser(
        "run",
        help="Run a decoupled, resumable benchmark suite against any external contestant command",
    )
    p_run.add_argument("--tasks-dir", required=True, help="Task bundles, or their common parent (e.g. examples) with --snapshot")
    p_run.add_argument("--out", required=True, help="Output directory for reports, logs, cache, and summaries")
    p_run.add_argument("--snapshot", default=None, help="Optional frozen snapshot manifest JSON")
    p_run.add_argument("--include-retired", action="store_true", help="Run retired snapshot entries as well")
    p_run.add_argument(
        "--tracks",
        nargs="+",
        choices=_TRACK_CHOICES,
        default=["B"],
        help="Track(s) to evaluate (default: B)",
    )
    p_run.add_argument(
        "--profile",
        choices=_PROFILE_CHOICES,
        default="functional",
        help="Track C verification profile (default: functional)",
    )
    p_run.add_argument(
        "--track-c-joint", action="store_true",
        help="Generate once per C task, then grade that submission on functional, concurrent and crash_recovery",
    )
    p_run.add_argument(
        "--track-a-joint", action="store_true",
        help="Report paired Track A scores in addition to separate A1 and A2 scores",
    )
    p_run.add_argument(
        "--lang",
        choices=["python", "node", "go"],
        default="python",
        help="(Track C) Export starter language (default: python)",
    )
    p_run.add_argument("--tasks", nargs="+", default=None, help="Optional subset of task_ids to run")
    p_run.add_argument("--exclude-tasks", nargs="+", default=None, help="Optional task_ids to skip")
    p_run.add_argument(
        "--include-private-anchors",
        action="store_true",
        help="Include private holdout anchors when running from an admin_full snapshot",
    )
    p_run.add_argument(
        "--contestant-cmd",
        required=True,
        help="JSON argv template (placeholders: {export_dir}, {output_path}, {task_id}, {track}, {profile}, {prompt_file}, {work_dir})",
    )
    p_run.add_argument("--model", required=True, help="Contestant model identifier")
    p_run.add_argument("--harness", required=True, help="Contestant harness identifier")
    p_run.add_argument("--harness-version", default="0.1", help="Contestant harness version")
    p_run.add_argument("--knowledge-cutoff", default=None, help="Model knowledge cutoff date (YYYY-MM-DD)")
    p_run.add_argument("--contestant-config", default=None, help="Optional JSON object of contestant config metadata")
    p_run.set_defaults(timeout_seconds=None)
    timeout_group = p_run.add_mutually_exclusive_group()
    timeout_group.add_argument("--timeout-seconds", type=float, help="Set an explicit per-task contestant wall-clock cap (default: no cap)")
    timeout_group.add_argument(
        "--no-contestant-timeout",
        dest="timeout_seconds",
        action="store_const",
        const=None,
        help="Disable the contestant wall-clock cap; grader and provider limits are unchanged",
    )
    p_run.add_argument("--retry-infra", action="store_true", help="Re-run cached tasks that previously ended in INFRA_ERROR")
    p_run.add_argument("--force-rerun", action="store_true", help="Ignore existing cache and re-run all tasks")
    p_run.add_argument(
        "--cache-from",
        action="append",
        default=None,
        help="Read-only historical run directory to reuse matching cached reports from (repeatable; enables delta-only runs)",
    )
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview cache hits vs items that would invoke the contestant without executing anything or writing files",
    )
    p_run.add_argument(
        "--sandbox",
        choices=["local", "docker"],
        default=None,
        help="Isolation backend for Track B / C / A1(exec_repro) / A2 grading (default: local; explicit flag required when exec_repro Track A1 is scheduled)",
    )
    p_run.add_argument("--docker-image", default=None, help="Docker grading image when --sandbox docker (default: slb-multilang:2027)")
    p_run.add_argument(
        "--contestant-sandbox",
        choices=["local", "docker"],
        default="local",
        help="Isolation backend for executing the contestant harness (use 'docker' with --sandbox docker for official_eligible=true)",
    )
    p_run.add_argument(
        "--contestant-docker-image",
        default=None,
        help="Docker image for --contestant-sandbox docker (default: slb-contestant:2027)",
    )
    p_run.add_argument(
        "--contestant-network",
        choices=["bridge", "none"],
        default="bridge",
        help="Network mode for contestant container (default: bridge for LLM API calls; never host)",
    )
    p_run.add_argument(
        "--contestant-env",
        action="append",
        default=None,
        help="Host environment variable name to pass through into contestant container without logging its value (repeatable)",
    )
    p_run.add_argument(
        "--contestant-mount",
        action="append",
        default=None,
        help="Extra read-only bind mount HOST_PATH:CONTAINER_PATH for contestant container (repeatable; never overlaps tasks_dir)",
    )
    p_run.add_argument("--require-official", action="store_true", help="Enforce official_eligible=true (requires both --contestant-sandbox docker and --sandbox docker)")
    p_run.add_argument("--no-keep-exports", action="store_true", help="Remove exported task dirs after grading")
    p_run.add_argument("--quiet", action="store_true", help="Suppress stderr progress lines")
    p_run.set_defaults(func=_cmd_run)

    p_sum = sub.add_parser(
        "summarize",
        help="Summarize grading reports with family macro-average and Full/Post-Cutoff dual views",
    )
    p_sum.add_argument(
        "--reports",
        nargs="+",
        required=True,
        help="One or more report JSON files or directories containing JSON reports",
    )
    p_sum.add_argument(
        "--tasks-dir",
        default=None,
        help="Optional trusted tasks directory to verify complete snapshot roster and metadata",
    )
    p_sum.add_argument(
        "--snapshot",
        default=None,
        help="Optional frozen snapshot JSON manifest to verify complete roster and content digests",
    )
    p_sum.add_argument(
        "--tracks",
        nargs="+",
        choices=_TRACK_CHOICES,
        default=None,
        help="Explicit track slice(s) required when verifying against --snapshot or --tasks-dir",
    )
    p_sum.add_argument(
        "--require-content-digest",
        action="store_true",
        help="Require every report to carry content_sha256 matching the frozen snapshot",
    )
    p_sum.add_argument(
        "--require-official",
        action="store_true",
        help="Reject any policy-overridden or non-official_eligible report",
    )
    p_sum.add_argument(
        "--track-a-joint",
        action="store_true",
        help="Aggregate paired Track A tasks; both reports are required and a task scores 1 only if both PASS",
    )
    p_sum.add_argument(
        "--track-c-joint",
        action="store_true",
        help="Aggregate Track C jointly across all 3 profiles (functional/sequential, concurrent, crash_recovery)",
    )
    p_sum.add_argument(
        "--track-c-joint-profiles",
        nargs="+",
        choices=["functional", "sequential", "concurrent", "crash_recovery"],
        default=None,
        help="Explicit subset (>= 2) of Track C profiles required for joint-pass aggregation",
    )
    p_sum.add_argument(
        "--knowledge-cutoff",
        default=None,
        help="Optional model knowledge cutoff date (YYYY-MM-DD) for Post-Cutoff view",
    )
    p_sum.add_argument("--model", default=None, help="Optional model identifier metadata")
    p_sum.add_argument("--harness", default=None, help="Optional harness identifier metadata")
    p_sum.add_argument("--snapshot-version", default=None, help="Optional snapshot version metadata")
    p_sum.add_argument("--include-retired", action="store_true", help="Use the complete Baseline Full as the primary snapshot view")
    p_sum.add_argument("--format", choices=("json", "markdown"), default="json", help="Summary output format (default: json)")
    p_sum.add_argument("--out", default=None, help="Optional path to write the summary")
    p_sum.set_defaults(func=_cmd_summarize)

    p_agt = sub.add_parser("verify-a-gt", help="Verify the ground truth for both parts of a paired Track A task")
    p_agt.add_argument("--task", required=True, help="Path to a paired Track A task directory")
    p_agt.add_argument(
        "--sandbox", choices=("local", "docker"), default="local",
        help="Run the A1 reproducer and A2 suites in this sandbox. Trusted scenario oracles run locally.",
    )
    p_agt.add_argument("--docker-image", default="slb-multilang:2027", help="Grading image for --sandbox docker")
    p_agt.set_defaults(func=_cmd_verify_a_gt)

    p_snap = sub.add_parser("snapshot", help="Freeze an immutable versioned benchmark snapshot manifest")
    p_snap.add_argument("--tasks-dir", required=True, help="Directory of task bundles")
    p_snap.add_argument("--version", required=True, help="Snapshot version identifier (e.g. v2027.03.0)")
    p_snap.add_argument("--created-date", default=None, help="Optional ISO date YYYY-MM-DD")
    p_snap.add_argument("--private-anchors", nargs="*", default=None, help="Task IDs designated as private holdout anchors")
    p_snap.add_argument("--retire-id", action="append", help="Retire all entries of this task ID (repeatable)")
    p_snap.add_argument("--retired-reason", help="Optional reason for tasks marked with --retire-id")
    p_snap.add_argument("--public", action="store_true", help="Emit leak-free public view (strips private anchor IDs)")
    p_snap.add_argument("--public-out", default=None, help="Optional separate path to write leak-free public view JSON")
    p_snap.add_argument("--out", default=None, help="Optional output path for snapshot JSON")
    p_snap.add_argument("--force", action="store_true", help="Allow overwriting existing output file(s)")
    p_snap.set_defaults(func=_cmd_snapshot)

    p_prof = sub.add_parser(
        "profile",
        help="Compute 5-dimension engineering capability profile and independent slice sub-leaderboards",
    )
    p_prof.add_argument(
        "--reports-dir",
        action="append",
        required=True,
        help="Evaluation output or reports directory (repeatable for append-only delta vaults)",
    )
    p_prof.add_argument("--snapshot", default=None, help="Optional frozen snapshot JSON for governance/quadrant metadata")
    p_prof.add_argument("--knowledge-cutoff", default="2026-10-01", help="Cutoff ISO date (default: 2026-10-01)")
    p_prof.add_argument("--include-retired", action="store_true", help="Include graduated/retired tasks (Full Baseline)")
    p_prof.add_argument("--out", default=None, help="Optional JSON output path")
    p_prof.set_defaults(func=_cmd_profile)

    p_audit = sub.add_parser(
        "audit-stats",
        help="Run zero-cost cohort statistical & psychometric audit (Wilson CI, McNemar, Bootstrap, KR-20, r_ir, Rasch 1PL)",
    )
    p_audit.add_argument("--snapshot", required=True, help="Frozen public snapshot JSON manifest")
    p_audit.add_argument(
        "--vault-active-dir",
        default=None,
        help="Archive directory containing finalized <model>/summary.json runs (auto-discovers complete models)",
    )
    p_audit.add_argument(
        "--model",
        action="append",
        default=None,
        help="Explicit model archive binding NAME=DIR[,DIR2...] (repeatable)",
    )
    p_audit.add_argument("--include-retired", action="store_true", help="Audit Full Baseline including retired tasks")
    p_audit.add_argument("--bootstrap-samples", type=int, default=10000, help="Bootstrap resamples for paired diff 95%% CI")
    p_audit.add_argument("--seed", type=int, default=20261208, help="Deterministic RNG seed for bootstrap CI")
    p_audit.add_argument("--format", choices=("json", "markdown"), default="json", help="Output format (default: json)")
    p_audit.add_argument("--out", default=None, help="Optional output file path")
    p_audit.set_defaults(func=_cmd_audit_stats)

    from .continuity.runner import register as register_continuity
    register_continuity(sub)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
