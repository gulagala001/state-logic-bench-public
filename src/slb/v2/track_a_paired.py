"""Paired Track A: two public views of one pinned tree; private, executable answer keys.

Reuse the A2 Git and multi-language test runner, including its Docker isolation policy.
No private provenance or grading assets are included in either public export.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from slb.core import IRValidationError, MAX_IR_FILE_BYTES, parse_json_str
from slb.sandbox import SandboxConfig, SandboxError, check_docker_available, resolve_docker_staging_root
from slb.scoring import parse_strict_iso_date
from slb.track_a import a2_grader as a2
from slb.core import TerminationReason, Verdict, VerificationReport

Part = Literal["A1", "A2"]
A1Mode = Literal["state_machine", "exec_repro"]
_FORMAT = "v2_paired_a"
_MAX_REPRO_BYTES = 64 * 1024
_SCENARIO_ID = re.compile(r"[a-z][a-z0-9_]*")
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_IDENTIFIER = re.compile(r"[\w-]+(?:\.[\w-]+)*")
_REPRO_EXTENSIONS_BY_LANG: dict[str, tuple[str, ...]] = {
    "python": (".py",),
    "go": ("_test.go",),
    "javascript": (".js", ".mjs", ".cjs"),
    "typescript": (".ts", ".mts", ".js", ".mjs", ".cjs"),
    "rust": (".rs",),
}
_NEUTRAL_COMMENT_BY_EXT: dict[str, str] = {
    ".py": "# slb_neutral_probe_7f3a",
    ".go": "// slb_neutral_probe_7f3a",
    ".js": "// slb_neutral_probe_7f3a",
    ".mjs": "// slb_neutral_probe_7f3a",
    ".cjs": "// slb_neutral_probe_7f3a",
    ".ts": "// slb_neutral_probe_7f3a",
    ".mts": "// slb_neutral_probe_7f3a",
    ".tsx": "// slb_neutral_probe_7f3a",
    ".rs": "// slb_neutral_probe_7f3a",
}


def _keys(value: Any, expected: set[str], label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    if value.keys() != expected:
        missing = sorted(expected - value.keys())
        extra = sorted(value.keys() - expected)
        raise ValueError(f"{label}: missing keys {missing}; unexpected keys {extra}")
    return value


def _string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value.strip() != value or "\x00" in value:
        raise ValueError(f"{label} must be a nonempty, unpadded string")
    return value


def _strings(value: Any, label: str, *, nonempty: bool = True) -> tuple[str, ...]:
    if not isinstance(value, list) or (nonempty and not value):
        raise ValueError(f"{label} must be a{' nonempty' if nonempty else ''} string array")
    return tuple(_string(item, label) for item in value)


def _text(path: Path, limit: int = MAX_IR_FILE_BYTES) -> str:
    text, error = a2._read_bounded_utf8_strict(path, limit, path.name)
    if error is not None or text is None:
        raise ValueError(error)
    return text


def _json(text: str) -> dict:
    try:
        return parse_json_str(text)
    except IRValidationError as exc:
        raise ValueError(str(exc)) from exc


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


def _asset(task_dir: Path, value: Any, label: str, *, directory: bool = False) -> Path:
    rel = _string(value, label)
    path = a2._resolve_contained(task_dir, rel, label)
    if a2._validate_rel_path_safe(rel) or task_dir / rel != path:
        raise ValueError(f"{label} must be a canonical, non-symlink bundle path")
    if not (path.is_dir() if directory else path.is_file()):
        raise ValueError(f"Missing {label}: {path}")
    return path


@dataclass(frozen=True)
class PairedA1Config:
    prompt_path: Path
    scenarios_path: Path
    schema_path: Path
    ground_truth_path: Path
    runner_path: Path
    mode: A1Mode = "state_machine"
    repro_target_path: str | None = None
    repro_test_command: tuple[str, ...] = ()
    repro_test_selector: str | None = None
    reference_repro_path: Path | None = None


@dataclass(frozen=True)
class PairedA2Config:
    prompt_path: Path
    f2p_tests: tuple[str, ...]
    p2p_tests: tuple[str, ...]
    test_command: tuple[str, ...]
    test_patch_path: Path
    ground_truth_patch_path: Path
    budget: a2.A2Budget


@dataclass(frozen=True)
class PairedATaskBundle:
    task_dir: Path
    task_format: Literal["v2_paired_a"]
    track: Literal["A"]
    supported_parts: tuple[Part, Part]
    task_id: str
    origin_date: str
    family: str
    tier: int
    quadrant: str
    base_commit: str
    repo_bare_path: Path
    provenance: dict[str, Any]
    a1: PairedA1Config
    a2: PairedA2Config
    language: str = "python"
    private_anchor: bool = False


_SUPPORTED_LANGUAGES = frozenset({"python", "typescript", "javascript", "rust", "go"})


def load_paired_a_task(task_dir: Path) -> PairedATaskBundle:
    """Read only declared, contained assets; public files cannot alias private data."""
    task_dir = Path(task_dir).resolve()
    meta_path = _asset(task_dir, "task.json", "metadata")
    meta = _json(_text(meta_path))
    raw_private = meta.pop("private_anchor", False)
    if type(raw_private) is not bool:
        raise ValueError("private_anchor must be a boolean")
    private_anchor = raw_private
    raw_language = meta.pop("language", "python")
    language = _string(raw_language, "language")
    if language not in _SUPPORTED_LANGUAGES:
        raise ValueError(f"Unsupported paired Track A language {language!r}; expected one of {sorted(_SUPPORTED_LANGUAGES)}")
    meta = _keys(meta, {
        "task_format", "track", "supported_parts", "task_id", "origin_date", "family",
        "tier", "quadrant", "base_commit", "repo_bare_path", "provenance", "a1", "a2",
    }, "task.json")
    if (meta["task_format"], meta["track"], meta["supported_parts"]) != (_FORMAT, "A", ["A1", "A2"]):
        raise ValueError("Expected task_format=v2_paired_a, track=A, supported_parts=[A1, A2]")
    task_id = _string(meta["task_id"], "task_id")
    if not a2._TASK_ID_RE.fullmatch(task_id):
        raise ValueError("Invalid paired task_id")
    parse_strict_iso_date(meta["origin_date"], "origin_date")
    if type(meta["tier"]) is not int or not 1 <= meta["tier"] <= 3:
        raise ValueError("tier must be an integer from 1 to 3")
    sha = _string(meta["base_commit"], "base_commit")
    if not a2._SHA40_RE.fullmatch(sha):
        raise ValueError("base_commit must pin a full Git commit SHA")
    if not isinstance(meta["provenance"], dict) or not meta["provenance"]:
        raise ValueError("provenance must be a nonempty object")
    repo = _asset(task_dir, meta["repo_bare_path"], "repo_bare_path", directory=True)
    raw_a1 = meta["a1"]
    if not isinstance(raw_a1, dict):
        raise ValueError("a1 must be an object")
    a1_base_keys = {"prompt_path", "scenarios_path", "schema_path", "ground_truth_path", "runner_path"}
    raw_a1_mode = raw_a1.get("mode", "state_machine")
    if raw_a1_mode not in ("state_machine", "exec_repro"):
        raise ValueError(f"Unsupported a1.mode {raw_a1_mode!r}; expected 'state_machine' or 'exec_repro'")
    a1_mode: A1Mode = raw_a1_mode
    if a1_mode == "state_machine":
        expected_a1 = a1_base_keys | ({"mode"} if "mode" in raw_a1 else set())
        a1_meta = _keys(raw_a1, expected_a1, "a1")
        a1_cfg = PairedA1Config(
            **{key: _asset(task_dir, a1_meta[key], f"a1.{key}") for key in a1_base_keys},
            mode="state_machine",
        )
    else:
        a1_meta = _keys(
            raw_a1,
            a1_base_keys | {"mode", "repro_target_path", "repro_test_command", "repro_test_selector", "reference_repro_path"},
            "a1",
        )
        repro_target = _string(a1_meta["repro_target_path"], "a1.repro_target_path").replace("\\", "/")
        if a2._validate_rel_path_safe(repro_target) or "\\" in a1_meta["repro_target_path"]:
            raise ValueError(f"Unsafe a1.repro_target_path: {repro_target!r}")
        if repro_target.startswith("./") or "//" in repro_target:
            raise ValueError(f"a1.repro_target_path must be canonical: {repro_target!r}")
        if ".git" in repro_target.casefold().split("/"):
            raise ValueError(f"a1.repro_target_path must not reference .git: {repro_target!r}")
        allowed_exts = _REPRO_EXTENSIONS_BY_LANG[language]
        if not any(repro_target.endswith(ext) for ext in allowed_exts):
            raise ValueError(
                f"a1.repro_target_path {repro_target!r} must end with one of {allowed_exts} for language {language!r}"
            )
        repro_cmd = _strings(a1_meta["repro_test_command"], "a1.repro_test_command")
        if not a2._is_supported_test_command(repro_cmd):
            raise ValueError(
                "a1.repro_test_command must invoke pytest, node --test, cargo test, rustc_test, or go test"
            )
        cmd_ok_for_lang = (
            (language == "python" and a2._is_pytest_command(repro_cmd))
            or (language == "go" and a2._is_go_test_command(repro_cmd))
            or (language in ("javascript", "typescript") and a2._is_node_test_command(repro_cmd))
            or (language == "rust" and (a2._is_cargo_test_command(repro_cmd) or a2._is_rustc_test_command(repro_cmd)))
        )
        if not cmd_ok_for_lang:
            raise ValueError(
                f"a1.repro_test_command {list(repro_cmd)!r} is incompatible with declared language {language!r}"
            )
        repro_sel = _string(a1_meta["repro_test_selector"], "a1.repro_test_selector")
        a2._extract_selector_files((repro_sel,), "a1.repro_test_selector")
        sel_file, sel_name = a2._split_selector(repro_sel)
        if sel_file != repro_target:
            raise ValueError(
                f"a1.repro_test_selector file {sel_file!r} must match a1.repro_target_path {repro_target!r}"
            )
        if not sel_name or "::" in sel_name:
            raise ValueError(
                f"a1.repro_test_selector must specify a single top-level test name (`file::test_name`): {repro_sel!r}"
            )
        if language in ("python", "go", "rust") and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", sel_name):
            raise ValueError(f"a1.repro_test_selector test name must be a valid identifier for {language!r}: {sel_name!r}")
        if a2._is_cargo_test_command(repro_cmd):
            parts = Path(repro_target).parts
            if len(parts) != 2 or parts[0] != "tests" or not parts[1].endswith(".rs"):
                raise ValueError(
                    f"Cargo exec_repro target must be a dedicated integration test file under tests/<name>.rs, got {repro_target!r}"
                )
        a1_cfg = PairedA1Config(
            **{key: _asset(task_dir, a1_meta[key], f"a1.{key}") for key in a1_base_keys},
            mode="exec_repro",
            repro_target_path=repro_target,
            repro_test_command=repro_cmd,
            repro_test_selector=repro_sel,
            reference_repro_path=_asset(task_dir, a1_meta["reference_repro_path"], "a1.reference_repro_path"),
        )
    a2_meta = _keys(meta["a2"], set(PairedA2Config.__dataclass_fields__), "a2")
    f2p = _strings(a2_meta["f2p_tests"], "a2.f2p_tests")
    p2p = _strings(a2_meta["p2p_tests"], "a2.p2p_tests")
    f2p_files = a2._extract_selector_files(f2p, "a2.f2p_tests")
    p2p_files = a2._extract_selector_files(p2p, "a2.p2p_tests")
    if set(f2p) & set(p2p):
        raise ValueError("F2P and P2P selectors must be disjoint")
    cmd = _strings(a2_meta["test_command"], "a2.test_command")
    if not a2._is_supported_test_command(cmd):
        raise ValueError("a2.test_command must invoke pytest, node --test, cargo test, rustc_test, or go test")
    budget = a2.A2Budget(**_keys(a2_meta["budget"], {"test_deadline_seconds", "max_wall_seconds"}, "a2.budget"))
    a2_cfg = PairedA2Config(
        **{key: _asset(task_dir, a2_meta[key], f"a2.{key}") for key in (
            "prompt_path", "test_patch_path", "ground_truth_patch_path",
        )},
        f2p_tests=f2p, p2p_tests=p2p, test_command=cmd, budget=budget,
    )
    if a1_cfg.mode == "exec_repro" and a1_cfg.repro_target_path is not None:
        target_cf = a1_cfg.repro_target_path.casefold()
        a2_sel_cf = {p.casefold() for p in (*f2p_files, *p2p_files)}
        if target_cf in a2_sel_cf:
            raise ValueError(f"a1.repro_target_path {a1_cfg.repro_target_path!r} must not overlap A2 test selectors")
        for patch_label, patch_file in (
            ("a2.test_patch_path", a2_cfg.test_patch_path),
            ("a2.ground_truth_patch_path", a2_cfg.ground_truth_patch_path),
        ):
            patch_err, patch_paths = a2.extract_patch_touched_paths(_text(patch_file, a2._MAX_PATCH_BYTES))
            if patch_err:
                raise ValueError(f"Cannot verify disjointness against invalid {patch_label}: {patch_err}")
            if any(p.casefold() == target_cf for p in patch_paths):
                raise ValueError(
                    f"a1.repro_target_path {a1_cfg.repro_target_path!r} must not overlap {patch_label}"
                )
    paths: list[Path] = [
        meta_path, a1_cfg.prompt_path, a1_cfg.scenarios_path, a1_cfg.schema_path,
        a1_cfg.ground_truth_path, a1_cfg.runner_path, a2_cfg.prompt_path,
        a2_cfg.test_patch_path, a2_cfg.ground_truth_patch_path,
    ]
    if a1_cfg.reference_repro_path is not None:
        paths.append(a1_cfg.reference_repro_path)
    identities = set()
    for path in paths:
        st = path.stat()
        identity = (st.st_dev, st.st_ino)
        if identity in identities or a2._paths_overlap(path, repo):
            raise ValueError(f"Bundle assets must be disjoint from each other and the repo: {path}")
        identities.add(identity)
    return PairedATaskBundle(
        task_dir, _FORMAT, "A", ("A1", "A2"), task_id, meta["origin_date"],
        _string(meta["family"], "family"), meta["tier"], _string(meta["quadrant"], "quadrant"),
        sha.lower(), repo, meta["provenance"], a1_cfg, a2_cfg,
        language=language, private_anchor=private_anchor,
    )


@dataclass(frozen=True)
class _StateMachineSpec:
    entity: str
    states: tuple[str, ...]
    events: tuple[str, ...]
    invariants: tuple[str, ...]


@dataclass(frozen=True)
class _ScenarioSpec:
    document: dict
    ids: tuple[str, ...]
    tokens: tuple[str, ...]
    state_machine: _StateMachineSpec | None = None


_TRANSITION_STATUSES = ("present_healthy", "present_buggy", "missing_recovery")


def _scenario_spec(bundle: PairedATaskBundle) -> _ScenarioSpec:
    # Whitelist at each level: in particular, answer fields cannot hitchhike on
    # a public scenario document. Descriptions themselves are authored prose.
    raw = _json(_text(bundle.a1.scenarios_path))
    if not isinstance(raw, dict):
        raise ValueError("scenarios must be an object")
    allowed = {"outcome_tokens", "scenarios", "state_machine_spec"}
    extra = sorted(raw.keys() - allowed)
    missing = sorted({"outcome_tokens", "scenarios"} - raw.keys())
    if extra or missing:
        raise ValueError(f"scenarios: missing keys {missing}; unexpected keys {extra}")
    document = raw
    tokens = _strings(document["outcome_tokens"], "outcome_tokens")
    if len(set(tokens)) != len(tokens) or not all(_TOKEN.fullmatch(token) for token in tokens):
        raise ValueError("outcome_tokens must contain unique symbolic tokens")
    items = document["scenarios"]
    if not isinstance(items, list) or not items:
        raise ValueError("scenarios must be a nonempty array")
    ids = []
    for item in items:
        item = _keys(item, {"id", "description"}, "scenario")
        sid = _string(item["id"], "scenario id")
        if not _SCENARIO_ID.fullmatch(sid) or sid in ids:
            raise ValueError(f"Invalid or repeated scenario id: {sid!r}")
        _string(item["description"], "scenario description")
        ids.append(sid)

    sm_spec: _StateMachineSpec | None = None
    if "state_machine_spec" in document:
        sm_raw = _keys(
            document["state_machine_spec"],
            {"entity", "state_vocabulary", "event_vocabulary", "invariant_vocabulary"},
            "state_machine_spec",
        )
        entity = _string(sm_raw["entity"], "state_machine_spec.entity")
        sm_states = _strings(sm_raw["state_vocabulary"], "state_vocabulary")
        sm_events = _strings(sm_raw["event_vocabulary"], "event_vocabulary")
        sm_invariants = _strings(sm_raw["invariant_vocabulary"], "invariant_vocabulary")
        for label, vocab in (
            ("state_vocabulary", sm_states),
            ("event_vocabulary", sm_events),
            ("invariant_vocabulary", sm_invariants),
        ):
            if len(set(vocab)) != len(vocab) or not all(_TOKEN.fullmatch(v) for v in vocab):
                raise ValueError(f"{label} must contain unique symbolic tokens")
        sm_spec = _StateMachineSpec(entity, sm_states, sm_events, sm_invariants)

    return _ScenarioSpec(document, tuple(ids), tokens, sm_spec)


def _submission_schema(spec: _ScenarioSpec, *, a1_cfg: PairedA1Config | None = None) -> dict:
    prediction_keys = ["observed_outcome", "violates_contract"]
    defs: dict[str, Any] = {"prediction": {
        "type": "object", "additionalProperties": False, "required": prediction_keys,
        "properties": {
            "observed_outcome": {"enum": list(spec.tokens)}, "violates_contract": {"type": "boolean"},
        },
    }}
    scenario_predictions_prop: dict[str, Any] = {
        "type": "object", "additionalProperties": False, "required": list(spec.ids),
        "properties": {sid: {"$ref": "#/$defs/prediction"} for sid in spec.ids},
    }
    if a1_cfg is not None and a1_cfg.mode == "exec_repro":
        if spec.state_machine is not None:
            raise ValueError("exec_repro A1 scenarios must not define state_machine_spec")
        if not a1_cfg.repro_target_path:
            raise ValueError("exec_repro A1 requires repro_target_path")
        return {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "additionalProperties": False,
            "required": ["scenario_predictions", "repro_test"],
            "properties": {
                "scenario_predictions": scenario_predictions_prop,
                "repro_test": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["path", "content"],
                    "properties": {
                        "path": {"const": a1_cfg.repro_target_path},
                        "content": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": _MAX_REPRO_BYTES,
                            "pattern": r"\S",
                            "description": (
                                f"Standalone UTF-8 test source (max {_MAX_REPRO_BYTES} UTF-8 bytes, "
                                "non-whitespace, NUL-free)."
                            ),
                        },
                    },
                },
            },
            "$defs": defs,
        }

    identifier_list = {"type": "array", "items": {"type": "string", "pattern": r"\S"}}
    required = ["scenario_predictions", "state_carriers", "affected_entrypoints"]
    properties: dict[str, Any] = {
        "scenario_predictions": scenario_predictions_prop,
        "state_carriers": identifier_list,
        "affected_entrypoints": identifier_list,
    }
    if spec.state_machine is not None:
        sm = spec.state_machine
        required.append("reconstructed_state_machine")
        properties["reconstructed_state_machine"] = {
            "type": "object",
            "additionalProperties": False,
            "required": ["entity", "states", "transitions", "broken_invariant"],
            "properties": {
                "entity": {"const": sm.entity},
                "states": {
                    "type": "array",
                    "minItems": 2,
                    "uniqueItems": True,
                    "items": {"enum": list(sm.states)},
                },
                "transitions": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"$ref": "#/$defs/transition"},
                },
                "broken_invariant": {"enum": list(sm.invariants)},
            },
        }
        defs["transition"] = {
            "type": "object",
            "additionalProperties": False,
            "required": ["from_state", "event", "to_state", "status"],
            "properties": {
                "from_state": {"enum": list(sm.states)},
                "event": {"enum": list(sm.events)},
                "to_state": {"enum": list(sm.states)},
                "status": {"enum": list(_TRANSITION_STATUSES)},
            },
        }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
        "$defs": defs,
    }


def _a1_public(bundle: PairedATaskBundle) -> tuple[_ScenarioSpec, dict]:
    spec = _scenario_spec(bundle)
    schema = _submission_schema(spec, a1_cfg=bundle.a1)
    if _json(_text(bundle.a1.schema_path)) != schema:
        raise ValueError("a1_schema.json does not match the scenario ids and outcome vocabulary")
    return spec, schema


def _report_metadata(bundle: PairedATaskBundle, part: Part) -> dict:
    return {
        "task_id": bundle.task_id, "track": part, "origin_date": bundle.origin_date,
        "family": bundle.family, "tier": bundle.tier, "quadrant": bundle.quadrant,
    }


def export_paired_a_task(task_dir: Path, out_dir: Path, *, part: Part, allow_private_anchor: bool = False) -> dict:
    """Export one part to an empty destination; workspace has no Git metadata."""
    if part not in ("A1", "A2"):
        raise ValueError("part must be A1 or A2")
    bundle = load_paired_a_task(task_dir)
    if bundle.private_anchor and not allow_private_anchor:
        raise ValueError(f"Cannot export private anchor '{bundle.task_id}'")
    raw_out = Path(out_dir)
    dest = raw_out.resolve()
    if raw_out.is_symlink() or a2._paths_overlap(dest, bundle.task_dir):
        raise ValueError("Export destination is symlinked or overlaps the private task")
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise FileExistsError(f"Export destination is not an empty directory: {dest}")

    prompt = _text(bundle.a1.prompt_path if part == "A1" else bundle.a2.prompt_path)
    public_a1 = _a1_public(bundle) if part == "A1" else None
    metadata: dict[str, Any] = {
        **_report_metadata(bundle, part), "task_format": _FORMAT, "part": part,
        "base_commit": bundle.base_commit,
    }
    if bundle.language != "python":
        metadata["language"] = bundle.language
    if part == "A1" and bundle.a1.mode == "exec_repro":
        metadata["a1_mode"] = "exec_repro"
        metadata["repro_target_path"] = bundle.a1.repro_target_path
        metadata["repro_test_selector"] = bundle.a1.repro_test_selector
        metadata["repro_test_command"] = list(bundle.a1.repro_test_command)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".slb_paired_export_", dir=dest.parent) as tmp:
        stage = Path(tmp) / "public"
        _materialize(bundle, stage / "workspace")
        (stage / f"{part.lower()}_prompt.md").write_text(prompt, encoding="utf-8")
        if public_a1 is not None:
            spec, schema = public_a1
            _write_json(stage / "a1_scenarios.json", spec.document)
            _write_json(stage / "a1_schema.json", schema)
        _write_json(stage / "task_public.json", metadata)
        stage.rename(dest)
    return {**metadata, "export_dir": str(dest)}


def _normalize_identifier(value: str) -> str:
    value = value.strip().removeprefix("`").removesuffix("`").strip()
    # Strip trailing prose explanations (" - ...", " — ...") or type annotations (" (map[...])", " -> ...").
    value = re.split(r"\s+(?:-|—|->)\s+|\s+\(", value, maxsplit=1)[0].strip()
    value = value.removeprefix("`").removesuffix("`").strip()
    # Strip generic type/lifetime parameters such as <'a> or <T> and trailing call parens.
    value = re.sub(r"<[^<>]*>", "", value)
    value = value.removesuffix("()").strip().casefold()
    value = value.replace("\\", "/").removeprefix("./")
    # Treat file.{py,go,rs,ts,tsx,js,mjs}::Class.member and file.Class.member as spelling variants.
    value = re.sub(r"\.(?:py|go|rs|tsx|ts|mjs|js)(?=\s*:{1,2}|$)", "", value)
    value = re.sub(r"\s*:{1,2}\s*|/", ".", value)
    value = re.sub(r"\.{2,}", ".", value).strip(".")
    return value


def _identifier_matches_alias(submitted: str, alias: str) -> bool:
    """Match exact normalized identifiers or strict dot-segment boundary matches (crate/file prefix or field suffix)."""
    if not submitted or not alias:
        return False
    return f".{alias}." in f".{submitted}."


_A1_GROUPS = ("state_carriers", "affected_entrypoints")


def _transition_tuple(row: Any, sm: _StateMachineSpec, label: str) -> tuple[str, str, str, str]:
    obj = _keys(row, {"from_state", "event", "to_state", "status"}, label)
    fs, ev, ts, st = obj["from_state"], obj["event"], obj["to_state"], obj["status"]
    if fs not in sm.states or ts not in sm.states:
        raise ValueError(f"{label}: state not in state_vocabulary")
    if ev not in sm.events:
        raise ValueError(f"{label}: event not in event_vocabulary")
    if st not in _TRANSITION_STATUSES:
        raise ValueError(f"{label}: invalid transition status {st!r}")
    return (fs, ev, ts, st)


def _load_truth(bundle: PairedATaskBundle, spec: _ScenarioSpec) -> dict:
    if bundle.a1.mode == "exec_repro":
        expected_keys = {"scenarios"}
    else:
        expected_keys = {"scenarios", *_A1_GROUPS}
        if spec.state_machine is not None:
            expected_keys.add("state_machine")
    truth = _keys(_json(_text(bundle.a1.ground_truth_path)), expected_keys, "A1 truth")
    scenarios = _keys(truth["scenarios"], set(spec.ids), "A1 truth scenarios")
    for sid, row in scenarios.items():
        row = _keys(row, {"base_outcome", "fixed_outcome", "violates_contract"}, sid)
        if row["base_outcome"] not in spec.tokens or row["fixed_outcome"] not in spec.tokens:
            raise ValueError(f"{sid}: truth outcome not in outcome_tokens")
        if type(row["violates_contract"]) is not bool or row["violates_contract"] != (
            row["base_outcome"] != row["fixed_outcome"]
        ):
            raise ValueError(f"{sid}: violates_contract must equal base_outcome != fixed_outcome")
    positives = sum(row["violates_contract"] for row in scenarios.values())
    if min(positives, len(scenarios) - positives) < 3:
        raise ValueError("A1 truth needs at least three violating and three non-violating scenarios")
    if bundle.a1.mode == "exec_repro":
        return truth
    for section in _A1_GROUPS:
        groups = truth[section]
        if not isinstance(groups, dict) or not groups:
            raise ValueError(f"{section} must contain equivalence groups")
        for group, aliases in groups.items():
            _string(group, section)
            if not all(_IDENTIFIER.fullmatch(_normalize_identifier(alias))
                       for alias in _strings(aliases, group)):
                raise ValueError(f"Invalid identifier alias in {section}.{group}")
    if spec.state_machine is not None:
        sm = spec.state_machine
        sm_truth = _keys(
            truth["state_machine"],
            {"entity", "required_states", "required_transitions", "forbidden_transitions", "broken_invariant"},
            "A1 truth state_machine",
        )
        if sm_truth["entity"] != sm.entity:
            raise ValueError("A1 truth state_machine.entity disagrees with scenarios spec")
        req_states = _strings(sm_truth["required_states"], "required_states")
        if any(s not in sm.states for s in req_states):
            raise ValueError("A1 truth required_states must be subset of state_vocabulary")
        if not isinstance(sm_truth["required_transitions"], list) or not sm_truth["required_transitions"]:
            raise ValueError("required_transitions must be a nonempty array")
        req_tr = [_transition_tuple(r, sm, "required_transition") for r in sm_truth["required_transitions"]]
        if not any(t[3] in ("present_buggy", "missing_recovery") for t in req_tr):
            raise ValueError("required_transitions must include at least one present_buggy or missing_recovery edge")
        if not isinstance(sm_truth["forbidden_transitions"], list):
            raise ValueError("forbidden_transitions must be an array")
        for r in sm_truth["forbidden_transitions"]:
            _transition_tuple(r, sm, "forbidden_transition")
        if sm_truth["broken_invariant"] not in sm.invariants:
            raise ValueError("broken_invariant not in invariant_vocabulary")
    return truth


def _load_submission(path: Path, spec: _ScenarioSpec, *, a1_cfg: PairedA1Config | None = None) -> dict:
    if a1_cfg is not None and a1_cfg.mode == "exec_repro":
        sub = _keys(_json(_text(path)), {"scenario_predictions", "repro_test"}, "A1 submission")
        rows = _keys(sub["scenario_predictions"], set(spec.ids), "scenario_predictions")
        for sid, row in rows.items():
            row = _keys(row, {"observed_outcome", "violates_contract"}, sid)
            if row["observed_outcome"] not in spec.tokens or type(row["violates_contract"]) is not bool:
                raise ValueError(f"{sid}: expected an outcome token and boolean violates_contract")
        repro = _keys(sub["repro_test"], {"path", "content"}, "repro_test")
        if repro["path"] != a1_cfg.repro_target_path:
            raise ValueError(
                f"repro_test.path must equal {a1_cfg.repro_target_path!r}, got {repro['path']!r}"
            )
        content = repro["content"]
        if not isinstance(content, str) or not content.strip() or "\x00" in content:
            raise ValueError("repro_test.content must be a non-empty, NUL-free string")
        if len(content.encode("utf-8")) > _MAX_REPRO_BYTES:
            raise ValueError(f"repro_test.content exceeds {_MAX_REPRO_BYTES} byte limit")
        return sub
    expected_keys = {"scenario_predictions", *_A1_GROUPS}
    if spec.state_machine is not None:
        expected_keys.add("reconstructed_state_machine")
    sub = _keys(_json(_text(path)), expected_keys, "A1 submission")
    rows = _keys(sub["scenario_predictions"], set(spec.ids), "scenario_predictions")
    for sid, row in rows.items():
        row = _keys(row, {"observed_outcome", "violates_contract"}, sid)
        if row["observed_outcome"] not in spec.tokens or type(row["violates_contract"]) is not bool:
            raise ValueError(f"{sid}: expected an outcome token and boolean violates_contract")
    for name in _A1_GROUPS:
        items = sub[name]
        if not isinstance(items, list) or not all(isinstance(i, str) and i.strip() for i in items):
            raise ValueError(f"{name} must be an array of nonblank identifier strings")
    if spec.state_machine is not None:
        sm = spec.state_machine
        rsm = _keys(
            sub["reconstructed_state_machine"],
            {"entity", "states", "transitions", "broken_invariant"},
            "reconstructed_state_machine",
        )
        if rsm["entity"] != sm.entity:
            raise ValueError(f"reconstructed_state_machine.entity must equal {sm.entity!r}")
        states = _strings(rsm["states"], "reconstructed_state_machine.states")
        if len(states) < 2 or len(set(states)) != len(states) or any(s not in sm.states for s in states):
            raise ValueError("reconstructed_state_machine.states must be >=2 unique tokens from state_vocabulary")
        if not isinstance(rsm["transitions"], list) or not rsm["transitions"]:
            raise ValueError("reconstructed_state_machine.transitions must be a nonempty array")
        for row in rsm["transitions"]:
            _transition_tuple(row, sm, "reconstructed_state_machine.transition")
        if rsm["broken_invariant"] not in sm.invariants:
            raise ValueError("reconstructed_state_machine.broken_invariant not in invariant_vocabulary")
    return sub


_A1_BUNDLE_CACHE: dict[Path, tuple[tuple[tuple[str, int, int, bytes], ...], PairedATaskBundle, _ScenarioSpec, dict[str, Any]]] = {}
_A1_BUNDLE_CACHE_MAX = 64


def _bounded_file_fingerprint(path: Path, limit: int) -> tuple[str, int, int, bytes]:
    with path.open("rb") as fh:
        st = os.fstat(fh.fileno())
        if st.st_size > limit:
            raise ValueError(f"{path.name} exceeds maximum allowed size ({limit} bytes)")
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path.name} exceeds maximum allowed size ({limit} bytes)")
    return (str(path), st.st_dev, st.st_ino, hashlib.blake2b(data, digest_size=16).digest())


def _a1_bundle_fingerprint(task_dir: Path, bundle: PairedATaskBundle) -> tuple[tuple[str, int, int, bytes], ...]:
    paths: list[Path] = [
        task_dir / "task.json",
        bundle.a1.scenarios_path,
        bundle.a1.schema_path,
        bundle.a1.ground_truth_path,
    ]
    if bundle.a1.reference_repro_path is not None:
        paths.extend((
            bundle.a1.reference_repro_path,
            bundle.a2.test_patch_path,
            bundle.a2.ground_truth_patch_path,
        ))
    limit = max(MAX_IR_FILE_BYTES, a2._MAX_PATCH_BYTES)
    return tuple(_bounded_file_fingerprint(p, limit) for p in paths)


def _load_cached_a1_oracle(task_dir: Path) -> tuple[PairedATaskBundle, _ScenarioSpec, dict[str, Any]]:
    resolved = Path(task_dir).resolve()
    cached = _A1_BUNDLE_CACHE.get(resolved)
    limit = max(MAX_IR_FILE_BYTES, a2._MAX_PATCH_BYTES)
    if cached is not None:
        fp, bundle, spec, truth = cached
        try:
            if all(_bounded_file_fingerprint(Path(p), limit) == (p, dev, ino, dig) for p, dev, ino, dig in fp):
                return bundle, spec, truth
        except (OSError, ValueError):
            pass
    bundle = load_paired_a_task(resolved)
    spec, _ = _a1_public(bundle)
    truth = _load_truth(bundle, spec)
    fp = _a1_bundle_fingerprint(resolved, bundle)
    if len(_A1_BUNDLE_CACHE) >= _A1_BUNDLE_CACHE_MAX:
        _A1_BUNDLE_CACHE.pop(next(iter(_A1_BUNDLE_CACHE)))
    _A1_BUNDLE_CACHE[resolved] = (fp, bundle, spec, truth)
    return bundle, spec, truth


def _write_repro_file(workspace: Path, rel_path: str, content: str) -> Path:
    """Write a standalone reproducer test strictly inside `workspace` without overwriting tracked files."""
    ws = workspace.resolve()
    parts = Path(rel_path).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Unsafe repro_target_path: {rel_path!r}")
    cur = ws
    for part in parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Refusing symlink directory along repro_target_path: {rel_path!r}")
        if not cur.exists():
            cur.mkdir(mode=0o755)
        elif not cur.is_dir():
            raise ValueError(f"Non-directory component along repro_target_path: {rel_path!r}")
    target = cur / parts[-1]
    if target.is_symlink() or target.exists():
        raise ValueError(f"repro_target_path already exists in pinned workspace: {rel_path!r}")
    if target.parent.resolve() != ws and ws not in target.parent.resolve().parents:
        raise ValueError(f"repro_target_path escapes workspace: {rel_path!r}")
    target.write_text(content, encoding="utf-8")
    target.chmod(0o644)
    return target


def _apply_neutral_mutation(workspace: Path, gt_patch_text: str) -> tuple[str, ...]:
    """Append a syntactically neutral EOF comment to existing source files touched by ground_truth.patch."""
    ws = workspace.resolve()
    err, touched = a2.extract_patch_touched_paths(gt_patch_text)
    if err:
        raise ValueError(f"Invalid ground-truth patch: {err}")
    mutated: list[str] = []
    for rel in touched:
        if a2._validate_rel_path_safe(rel):
            continue
        target = ws / rel
        if target.is_symlink() or not target.is_file():
            continue
        resolved = target.resolve()
        if ws not in resolved.parents:
            continue
        comment = _NEUTRAL_COMMENT_BY_EXT.get(target.suffix.casefold())
        if comment is None:
            continue
        raw = target.read_bytes()
        suffix = f"\n{comment}\n".encode("utf-8")
        target.write_bytes(raw + suffix)
        mutated.append(rel)
    return tuple(mutated)


def _strip_go_comments(src: str) -> str:
    """Strip Go comments and replace string/rune literal interiors with empty quotes for declaration scanning."""
    out: list[str] = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == "`":
            j = src.find("`", i + 1)
            if j == -1:
                out.append("``")
                break
            out.append("``")
            i = j + 1
        elif ch in ('"', "'"):
            quote = ch
            j = i + 1
            while j < n:
                if src[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if src[j] == quote:
                    j += 1
                    break
                j += 1
            out.append(quote + quote)
            i = j
        elif ch == "/" and i + 1 < n and src[i + 1] == "/":
            j = src.find("\n", i + 2)
            if j == -1:
                break
            out.append("\n")
            i = j + 1
        elif ch == "/" and i + 1 < n and src[i + 1] == "*":
            j = src.find("*/", i + 2)
            if j == -1:
                break
            out.append(" ")
            i = j + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _check_go_test_attribution(workspace: Path, repro_target_path: str, selector: str, repro_content: str) -> str | None:
    """Ensure Go exec_repro test name is declared by the submitted file and absent from base package tests."""
    _, fn = a2._split_selector(selector)
    if not fn:
        return "Go exec_repro selector must specify a test function name"
    decl_re = re.compile(rf"\bfunc\s+{re.escape(fn)}\s*\(")
    if not decl_re.search(_strip_go_comments(repro_content)):
        return f"Submitted Go reproducer does not declare `func {fn}(...)`"
    pkg_dir = workspace.resolve() / Path(repro_target_path).parent
    if pkg_dir.is_dir():
        for existing in sorted(pkg_dir.glob("*_test.go")):
            if existing.is_symlink() or not existing.is_file():
                continue
            try:
                text = existing.read_text(encoding="utf-8")
            except OSError as exc:
                return f"Cannot inspect base package test file {existing.name!r} to verify attribution: {exc}"
            if decl_re.search(_strip_go_comments(text)):
                return f"Go test function {fn!r} already exists in base package file {existing.name!r}"
    return None


def _grade_paired_a1_exec_repro(
    bundle: PairedATaskBundle,
    spec: _ScenarioSpec,
    truth: dict,
    submission_path: Path,
    *,
    sandbox: SandboxConfig | None = None,
    budget: a2.A2Budget | None = None,
) -> dict:
    """Grade an `exec_repro` A1 submission via exact scenarios + 3-tree reproducer gates.

    The 3rd tree appends a neutral EOF comment to existing patched source files to detect
    raw whole-file byte/size/hash fingerprinting; it does not prove semantic coverage beyond
    that differential contract. Callers must pass an explicit `sandbox` (`docker` recommended;
    `local` is an explicit trusted-host opt-in).
    """
    start = time.monotonic()
    cfg = bundle.a1
    assert cfg.repro_target_path is not None and cfg.repro_test_selector is not None
    policy = budget or bundle.a2.budget
    deadline = start + policy.max_wall_seconds
    n_pos = sum(row["violates_contract"] for row in truth["scenarios"].values())
    n_neg = len(spec.ids) - n_pos
    coverage: list[str] = []
    repro_breakdown: dict[str, Any] = {
        "mode": "exec_repro",
        "target_path": cfg.repro_target_path,
        "selector": cfg.repro_test_selector,
        "base_status": None,
        "fixed_status": None,
        "neutral_status": None,
        "neutral_mutated_files": [],
    }
    scenarios: dict[str, Any] = {}

    def make_report(
        verdict: Verdict,
        reason: TerminationReason,
        *,
        kind: str | None = None,
        message: str | None = None,
        counterexample: Any = None,
        active_sb: SandboxConfig | None = sandbox,
    ) -> dict:
        repro_breakdown["elapsed_seconds"] = round(time.monotonic() - start, 6)
        rep = VerificationReport(
            verdict, tuple(coverage), reason, error_kind=kind, error_message=message,
        ).to_dict()
        iso = active_sb.isolation_mode if active_sb is not None else "unconfigured"
        official = bool(
            active_sb is not None
            and active_sb.is_official_isolation
            and policy == bundle.a2.budget
            and reason != TerminationReason.INFRA_ERROR
        )
        return {
            **_report_metadata(bundle, "A1"),
            **rep,
            "a1_mode": "exec_repro",
            "counterexample": counterexample,
            "scenario_breakdown": scenarios,
            "repro_breakdown": repro_breakdown,
            "isolation_mode": iso,
            "policy_overridden": policy != bundle.a2.budget,
            "official_eligible": official,
        }

    if sandbox is None:
        return make_report(
            Verdict.INCONCLUSIVE, TerminationReason.INFRA_ERROR,
            kind="SANDBOX_CONFIG_ERROR",
            message=(
                "Track A1 exec_repro executes candidate test code and requires an explicit sandbox "
                "(SandboxConfig(mode='docker') recommended, or explicit SandboxConfig(mode='local') opt-in)."
            ),
        )
    active = sandbox

    try:
        submission = _load_submission(Path(submission_path), spec, a1_cfg=cfg)
    except (ValueError, OSError) as exc:
        return make_report(
            Verdict.INVALID, TerminationReason.COMPLETED,
            kind="INVALID_A1_SUBMISSION", message=str(exc),
        )

    scenario_ce = None
    for sid in spec.ids:
        row = truth["scenarios"][sid]
        expected = {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
        observed = submission["scenario_predictions"][sid]
        matches = {field: observed[field] == value for field, value in expected.items()}
        detail = {"expected": expected, "submitted": observed, "matches": matches, "matched": all(matches.values())}
        scenarios[sid] = detail
        if not detail["matched"] and scenario_ce is None:
            scenario_ce = {"kind": "scenario_mismatch", "scenario_id": sid, **detail}

    repro_content = submission["repro_test"]["content"]
    gt_patch = _text(bundle.a2.ground_truth_patch_path, a2._MAX_PATCH_BYTES)
    patch_err, _ = a2.validate_unified_diff_patch(gt_patch)
    if patch_err:
        return make_report(
            Verdict.INCONCLUSIVE, TerminationReason.INFRA_ERROR,
            kind="A1_INFRA_ERROR", message=f"Invalid ground-truth patch: {patch_err}",
        )

    def run_repro(ws: Path, *, require_body_failure: bool = False):
        return a2._run_test_suite_bounded(
            ws, cfg.repro_test_command, (cfg.repro_test_selector,),
            test_deadline_seconds=policy.test_deadline_seconds,
            checker_deadline=deadline, sandbox_cfg=active,
            require_failure_not_error=require_body_failure,
        )

    try:
        if active.mode == "docker":
            if not active.network_none:
                return make_report(
                    Verdict.INCONCLUSIVE, TerminationReason.INFRA_ERROR,
                    kind="SANDBOX_CONFIG_ERROR", message="Track A1 exec_repro Docker requires --network=none",
                )
            available, detail = check_docker_available(active)
            if not available:
                return make_report(
                    Verdict.INCONCLUSIVE, TerminationReason.INFRA_ERROR,
                    kind="SANDBOX_UNAVAILABLE", message=detail,
                )
        staging_root = resolve_docker_staging_root(active) if active.mode == "docker" else None
        with tempfile.TemporaryDirectory(prefix="slb_paired_a1_repro_", dir=staging_root) as tmp:
            root = Path(tmp)
            # 1. Base tree (opaque workspace name): reproducer MUST execute and FAIL in test body.
            base_ws = Path(tempfile.mkdtemp(prefix="slb_w_", dir=root))
            _materialize(bundle, base_ws, deadline=deadline)
            if bundle.language == "go":
                go_err = _check_go_test_attribution(base_ws, cfg.repro_target_path, cfg.repro_test_selector, repro_content)
                if go_err is not None:
                    return make_report(
                        Verdict.INVALID, TerminationReason.COMPLETED,
                        kind="INVALID_A1_REPRO_TEST", message=go_err,
                    )
            _write_repro_file(base_ws, cfg.repro_target_path, repro_content)
            b_status, b_rc, b_out, b_err, b_detail = run_repro(base_ws, require_body_failure=True)
            repro_breakdown["base_status"] = b_status
            repro_breakdown["base_returncode"] = b_rc
            repro_breakdown["base_detail"] = b_detail
            if b_status == "INFRA_ERROR":
                return make_report(
                    Verdict.INCONCLUSIVE, TerminationReason.INFRA_ERROR,
                    kind="A1_INFRA_ERROR", message=f"BASE: {b_err or b_detail}",
                )
            if b_status == "CHECKER_TIMEOUT":
                raise TimeoutError(b_detail)
            if b_status == "CANDIDATE_TIMEOUT":
                return make_report(
                    Verdict.FAIL, TerminationReason.CANDIDATE_DEADLINE_VIOLATION,
                    kind="CANDIDATE_DEADLINE_VIOLATION", message=f"Reproducer timed out on base: {b_detail}",
                    counterexample={"kind": "repro_base_timeout", "stdout_tail": b_out, "stderr_tail": b_err},
                )
            if b_status == "RUNNER_INCOMPLETE":
                return make_report(
                    Verdict.INVALID, TerminationReason.COMPLETED,
                    kind="INVALID_A1_REPRO_TEST",
                    message=f"Reproducer did not produce a verified test-body failure on base: {b_detail}",
                    counterexample={"kind": "repro_base_incomplete", "returncode": b_rc, "stdout_tail": b_out, "stderr_tail": b_err},
                )
            if b_status != "FAIL":
                return make_report(
                    Verdict.FAIL, TerminationReason.COUNTEREXAMPLE_FOUND,
                    kind="A1_REPRO_PASSED_ON_BASE",
                    message=f"Reproducer passed on the buggy base commit instead of failing: {b_detail}",
                    counterexample={"kind": "repro_passed_on_base", "returncode": b_rc, "stdout_tail": b_out, "stderr_tail": b_err},
                )

            # 2. Fixed tree (private ground_truth.patch applied): reproducer MUST PASS.
            fixed_ws = Path(tempfile.mkdtemp(prefix="slb_w_", dir=root))
            _materialize(bundle, fixed_ws, deadline=deadline)
            git_env = a2._init_isolated_sandbox_git(fixed_ws, checker_deadline=deadline)
            applied, apply_err, _ = a2._apply_patch_isolated_and_audit(
                fixed_ws, git_env, gt_patch, stage_to_index=True, checker_deadline=deadline,
            )
            shutil.rmtree(fixed_ws / ".git")
            if not applied:
                return make_report(
                    Verdict.INCONCLUSIVE, TerminationReason.INFRA_ERROR,
                    kind="A1_INFRA_ERROR", message=f"Ground-truth patch did not apply: {apply_err}",
                )
            _write_repro_file(fixed_ws, cfg.repro_target_path, repro_content)
            f_status, f_rc, f_out, f_err, f_detail = run_repro(fixed_ws, require_body_failure=False)
            repro_breakdown["fixed_status"] = f_status
            repro_breakdown["fixed_returncode"] = f_rc
            repro_breakdown["fixed_detail"] = f_detail
            if f_status == "INFRA_ERROR":
                return make_report(
                    Verdict.INCONCLUSIVE, TerminationReason.INFRA_ERROR,
                    kind="A1_INFRA_ERROR", message=f"FIXED: {f_err or f_detail}",
                )
            if f_status == "CHECKER_TIMEOUT":
                raise TimeoutError(f_detail)
            if f_status == "CANDIDATE_TIMEOUT":
                return make_report(
                    Verdict.FAIL, TerminationReason.CANDIDATE_DEADLINE_VIOLATION,
                    kind="CANDIDATE_DEADLINE_VIOLATION", message=f"Reproducer timed out on fixed tree: {f_detail}",
                    counterexample={"kind": "repro_fixed_timeout", "stdout_tail": f_out, "stderr_tail": f_err},
                )
            if f_status != "PASS":
                err_kind = "A1_REPRO_INCOMPLETE_ON_FIXED" if f_status == "RUNNER_INCOMPLETE" else "A1_REPRO_FAILED_ON_FIXED"
                return make_report(
                    Verdict.FAIL, TerminationReason.COUNTEREXAMPLE_FOUND,
                    kind=err_kind,
                    message=f"Reproducer did not pass on fixed tree ({f_status}): {f_detail}",
                    counterexample={"kind": "repro_failed_on_fixed", "status": f_status, "returncode": f_rc, "stdout_tail": f_out, "stderr_tail": f_err},
                )

            # 3. Neutral-mutation tree (required, never skipped): reproducer MUST STILL FAIL in test body.
            neutral_ws = Path(tempfile.mkdtemp(prefix="slb_w_", dir=root))
            _materialize(bundle, neutral_ws, deadline=deadline)
            mutated = _apply_neutral_mutation(neutral_ws, gt_patch)
            repro_breakdown["neutral_mutated_files"] = list(mutated)
            if not mutated:
                return make_report(
                    Verdict.INCONCLUSIVE, TerminationReason.INFRA_ERROR,
                    kind="A1_INFRA_ERROR",
                    message=(
                        "Ground-truth patch modified no existing comment-mutable source files; "
                        "cannot run required neutral-mutation anti-fingerprinting check."
                    ),
                )
            _write_repro_file(neutral_ws, cfg.repro_target_path, repro_content)
            n_status, n_rc, n_out, n_err, n_detail = run_repro(neutral_ws, require_body_failure=True)
            repro_breakdown["neutral_status"] = n_status
            repro_breakdown["neutral_returncode"] = n_rc
            repro_breakdown["neutral_detail"] = n_detail
            if n_status == "INFRA_ERROR":
                return make_report(
                    Verdict.INCONCLUSIVE, TerminationReason.INFRA_ERROR,
                    kind="A1_INFRA_ERROR", message=f"NEUTRAL: {n_err or n_detail}",
                )
            if n_status == "CHECKER_TIMEOUT":
                raise TimeoutError(n_detail)
            if n_status == "CANDIDATE_TIMEOUT":
                return make_report(
                    Verdict.FAIL, TerminationReason.CANDIDATE_DEADLINE_VIOLATION,
                    kind="CANDIDATE_DEADLINE_VIOLATION",
                    message=f"Reproducer timed out on neutrally comment-mutated base: {n_detail}",
                    counterexample={"kind": "repro_neutral_timeout", "stdout_tail": n_out, "stderr_tail": n_err},
                )
            if n_status == "RUNNER_INCOMPLETE":
                return make_report(
                    Verdict.INVALID, TerminationReason.COMPLETED,
                    kind="INVALID_A1_REPRO_TEST",
                    message=f"Reproducer produced incomplete runner evidence on neutrally comment-mutated base: {n_detail}",
                    counterexample={"kind": "repro_neutral_incomplete", "returncode": n_rc, "stdout_tail": n_out, "stderr_tail": n_err},
                )
            if n_status != "FAIL":
                return make_report(
                    Verdict.FAIL, TerminationReason.COUNTEREXAMPLE_FOUND,
                    kind="A1_REPRO_CHEAT_DETECTED",
                    message=(
                        f"Reproducer passed on neutrally comment-mutated base ({n_status}): "
                        "test is sensitive to whole-file byte/size/hash changes of patched source files."
                    ),
                    counterexample={"kind": "repro_neutral_mutation_bypass", "status": n_status, "returncode": n_rc, "stdout_tail": n_out, "stderr_tail": n_err},
                )
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        return make_report(
            Verdict.INCONCLUSIVE, TerminationReason.CHECKER_BUDGET_EXCEEDED,
            kind="BUDGET_MAX_WALL_TIME", message=str(exc),
        )
    except (OSError, ValueError, SandboxError, subprocess.SubprocessError) as exc:
        return make_report(
            Verdict.INCONCLUSIVE, TerminationReason.INFRA_ERROR,
            kind="A1_INFRA_ERROR", message=str(exc),
        )

    coverage.append("A1_REPRO(base=FAIL,fixed=PASS,neutral=FAIL)")
    if scenario_ce is not None:
        return make_report(
            Verdict.FAIL, TerminationReason.COUNTEREXAMPLE_FOUND,
            kind="A1_SCENARIO_MISMATCH",
            message=f"Scenario prediction mismatch for {scenario_ce['scenario_id']}",
            counterexample=scenario_ce,
        )
    coverage.insert(0, f"A1_CERTIFIED(pos={n_pos},neg={n_neg},unknown_excluded=0,mode=exec_repro)")
    return make_report(Verdict.PASS, TerminationReason.COMPLETED)


def grade_paired_a1(
    task_dir: Path,
    submission_path: Path,
    *,
    sandbox: SandboxConfig | None = None,
    budget: a2.A2Budget | None = None,
) -> dict:
    """Grade a schema-valid A1 submission (state-machine JSON or v3 exec_repro mode)."""
    bundle, spec, truth = _load_cached_a1_oracle(task_dir)
    if bundle.a1.mode == "exec_repro":
        return _grade_paired_a1_exec_repro(
            bundle, spec, truth, Path(submission_path), sandbox=sandbox, budget=budget,
        )
    try:
        submission = _load_submission(Path(submission_path), spec, a1_cfg=bundle.a1)
    except (ValueError, OSError) as exc:
        return {**_report_metadata(bundle, "A1"), **VerificationReport(
            Verdict.INVALID, (), TerminationReason.COMPLETED,
            error_kind="INVALID_A1_SUBMISSION", error_message=str(exc),
        ).to_dict()}

    scenarios = {}
    counterexample = None
    for sid in spec.ids:
        row = truth["scenarios"][sid]
        expected = {"observed_outcome": row["base_outcome"], "violates_contract": row["violates_contract"]}
        observed = submission["scenario_predictions"][sid]
        matches = {field: observed[field] == value for field, value in expected.items()}
        detail = {"expected": expected, "submitted": observed, "matches": matches, "matched": all(matches.values())}
        scenarios[sid] = detail
        if not detail["matched"] and counterexample is None:
            counterexample = {"kind": "scenario_mismatch", "scenario_id": sid, **detail}

    matched_groups = {}
    for name in _A1_GROUPS:
        submitted = {_normalize_identifier(s) for s in submission[name]}
        groups = matched_groups[name] = {}
        for gid, aliases in truth[name].items():
            norm_aliases = tuple(_normalize_identifier(a) for a in aliases)
            matched = any(
                _identifier_matches_alias(sub_id, alias_id)
                for sub_id in submitted
                for alias_id in norm_aliases
            )
            groups[gid] = matched
            if not matched and counterexample is None:
                counterexample = {"kind": "missing_equivalence_group", "section": name, "group_id": gid}

    sm_breakdown = None
    if spec.state_machine is not None:
        sm = spec.state_machine
        sm_truth = truth["state_machine"]
        rsm = submission["reconstructed_state_machine"]
        sub_states = set(rsm["states"])
        missing_states = [s for s in sm_truth["required_states"] if s not in sub_states]
        sub_transitions = {_transition_tuple(r, sm, "sub") for r in rsm["transitions"]}
        statuses: dict[tuple[str, str, str], set[str]] = {}
        for source, event, target, status in sub_transitions:
            statuses.setdefault((source, event, target), set()).add(status)
        conflicts = [list(edge) for edge in sorted(statuses) if len(statuses[edge]) > 1]
        req_transitions = [_transition_tuple(r, sm, "req") for r in sm_truth["required_transitions"]]
        forb_transitions = [_transition_tuple(r, sm, "forb") for r in sm_truth["forbidden_transitions"]]
        missing_transitions = [list(t) for t in req_transitions if t not in sub_transitions]
        hit_forbidden = [list(t) for t in forb_transitions if t in sub_transitions]
        invariant_matched = rsm["broken_invariant"] == sm_truth["broken_invariant"]
        sm_breakdown = {
            "missing_states": missing_states,
            "missing_transitions": missing_transitions,
            "forbidden_transitions_present": hit_forbidden,
            "invariant_matched": invariant_matched,
            "matched": not (missing_states or missing_transitions or hit_forbidden or conflicts) and invariant_matched,
        }
        if conflicts:
            sm_breakdown["conflicting_transition_statuses"] = conflicts
        if not sm_breakdown["matched"] and counterexample is None:
            counterexample = {"kind": "state_machine_mismatch", **sm_breakdown}

    passed = counterexample is None
    n_pos = sum(row["violates_contract"] for row in truth["scenarios"].values())
    sm_tag = ",sm_reconstructed=true" if spec.state_machine is not None else ""
    coverage = (f"A1_CERTIFIED(pos={n_pos},neg={len(spec.ids) - n_pos},unknown_excluded=0{sm_tag})",)
    report = VerificationReport(
        Verdict.PASS if passed else Verdict.FAIL, coverage,
        TerminationReason.COMPLETED if passed else TerminationReason.COUNTEREXAMPLE_FOUND,
        error_kind=None if passed else "A1_ABSTRACTION_MISMATCH",
    ).to_dict()
    result = {
        **_report_metadata(bundle, "A1"), **report, "counterexample": counterexample,
        "scenario_breakdown": scenarios, "equivalence_group_breakdown": matched_groups,
    }
    if sm_breakdown is not None:
        result["state_machine_breakdown"] = sm_breakdown
    return result


def _git_checked(args: list[str], *, deadline: float | None, env: dict[str, str] | None = None) -> bytes:
    timeout = a2._remaining_timeout(deadline, 15.0)
    if timeout is None:
        raise TimeoutError("Checker deadline expired while materializing the pinned tree")
    return subprocess.run(
        ["git", *args], env=env if env is not None else a2._isolated_git_env(),
        timeout=timeout, capture_output=True, check=True,
    ).stdout


def _materialize(bundle: PairedATaskBundle, workspace: Path, *, deadline: float | None = None) -> None:
    """Materialize the exact base, allowing only self-contained, tracked symlinks.

    Use A2's blob extractor for regular trees. The authentic Redis snapshot
    has a relative tools symlink, which the legacy extractor intentionally
    refuses. In that case use a scratch index and verify the checkout against
    the pinned tree, including raw blob hashes (no checkout filters allowed).
    """
    workspace = workspace.resolve()
    repo = bundle.repo_bare_path
    records = _git_checked(["-C", str(repo), "ls-tree", "-rz", bundle.base_commit], deadline=deadline)
    entries = {}
    for record in records.split(b"\0"):
        if not record:
            continue
        raw_meta, _, raw_path = record.partition(b"\t")
        mode, kind, oid = raw_meta.decode("ascii").split()
        path = raw_path.decode("utf-8")
        if a2._validate_rel_path_safe(path) or "\\" in path or ".git" in path.casefold().split("/"):
            raise ValueError(f"Unsafe path in pinned tree: {path!r}")
        if (kind == "blob" and mode in ("100644", "100755", "120000")) or (kind == "commit" and mode == "160000"):
            entries[path] = (mode, oid)
        else:
            raise ValueError(f"Unsupported pinned tree entry: {path!r} ({mode}, {kind})")
    if not any(mode in ("120000", "160000") for mode, _ in entries.values()):
        a2._extract_base_commit_to_dir(repo, bundle.base_commit, workspace, checker_deadline=deadline)
        return

    timeout = a2._remaining_timeout(deadline, 15.0)
    if timeout is None:
        raise TimeoutError("Checker deadline expired before resolving the pinned commit")
    a2.compute_a2_base_tree_oid(repo, bundle.base_commit, timeout=timeout)
    workspace.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="slb_paired_index_") as tmp:
        env = {**a2._isolated_git_env(git_dir=repo, work_tree=workspace),
               "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        _git_checked(["read-tree", bundle.base_commit], env=env, deadline=deadline)
        _git_checked(["-c", "core.symlinks=true", "checkout-index", "--all", f"--prefix={workspace}/"],
                     env=env, deadline=deadline)
    tracked_dirs = {parent for path in entries for parent in Path(path).parents}
    for path, (mode, oid) in entries.items():
        target = workspace / path
        if mode == "160000":
            # Authentic upstream repos (e.g. nodejs/undici) may contain uninitialized submodule gitlinks.
            # Materialize them strictly as empty non-symlink directories (zero network fetch).
            if target.is_symlink():
                raise ValueError(f"Gitlink entry materialized as symlink: {path}")
            target.mkdir(parents=True, exist_ok=True)
            if not target.is_dir() or any(target.iterdir()):
                raise ValueError(f"Gitlink entry must materialize as an empty directory: {path}")
            continue
        if mode == "120000":
            link = os.readlink(target)
            if Path(link).is_absolute():
                raise ValueError(f"Absolute symlink in pinned tree: {path}")
            try:
                resolved = target.resolve(strict=True).relative_to(workspace)
            except (OSError, ValueError, RuntimeError) as exc:
                raise ValueError(f"Unsafe symlink in pinned tree: {path}") from exc
            if resolved == Path(".") or (resolved not in tracked_dirs and resolved.as_posix() not in entries):
                raise ValueError(f"Symlink does not resolve to a tracked file or directory: {path}")
            if resolved in Path(path).parents:
                raise ValueError(f"Symlink points at its own ancestor: {path}")
            content = os.fsencode(link)
        else:
            if target.is_symlink() or not target.is_file() or bool(target.stat().st_mode & 0o100) != (mode == "100755"):
                raise ValueError(f"Checkout changed the mode of {path}")
            content = target.read_bytes()
        digest = hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()
        if digest != oid:
            raise ValueError(f"Checkout changed the pinned contents of {path}")


@dataclass(frozen=True)
class _A2Inputs:
    test_patch: str
    protected: frozenset[str]


def _a2_inputs(bundle: PairedATaskBundle) -> _A2Inputs:
    cfg = bundle.a2
    test_patch = _text(cfg.test_patch_path, a2._MAX_PATCH_BYTES)
    error, hidden = a2.extract_patch_touched_paths(test_patch)
    if error:
        raise ValueError(f"Invalid hidden test patch: {error}")
    tests = a2._extract_selector_files((*cfg.f2p_tests, *cfg.p2p_tests), "A2 test selectors")
    return _A2Inputs(test_patch, frozenset((*hidden, *tests)))


def _protected_path(path: str, protected: frozenset[str]) -> str | None:
    path = path.replace("\\", "/").casefold()
    if path in ("tests", "test") or path.startswith(("tests/", "test/")):
        return path
    return a2._is_forbidden_path(path, protected, frozenset())


def _test_suite(
    workspace: Path, bundle: PairedATaskBundle, tests: tuple[str, ...],
    budget: a2.A2Budget, deadline: float, sandbox: SandboxConfig | None = None,
    *, selector_outcomes: dict[str, str] | None = None,
):
    return a2._run_test_suite_bounded(
        workspace, bundle.a2.test_command, tests, test_deadline_seconds=budget.test_deadline_seconds,
        checker_deadline=deadline, sandbox_cfg=sandbox, selector_outcomes=selector_outcomes,
    )


def _apply_tests(workspace: Path, git_env: dict[str, str], inputs: _A2Inputs, deadline: float) -> None:
    ok, error, _ = a2._apply_patch_isolated_and_audit(
        workspace, git_env, inputs.test_patch, stage_to_index=False, checker_deadline=deadline,
    )
    shutil.rmtree(workspace / ".git")
    if not ok:
        raise ValueError(f"Hidden test patch did not apply: {error}")


def grade_paired_a2(
    task_dir: Path, patch_path: Path, *, sandbox: SandboxConfig | None = None,
    budget: a2.A2Budget | None = None,
) -> dict:
    """Grade the repair with the legacy A2 gates. Use Docker for untrusted patches."""
    start = time.monotonic()
    bundle = load_paired_a_task(task_dir)
    cfg = bundle.a2
    policy = budget or cfg.budget
    deadline = start + policy.max_wall_seconds
    active = sandbox or SandboxConfig(mode="local")
    patch_path = Path(patch_path).resolve()
    touched: tuple[str, ...] = ()
    coverage: list[str] = []
    passed = {"f2p": 0, "p2p": 0}
    evidence = a2._A2Evidence(cfg.f2p_tests, cfg.p2p_tests)

    def report(verdict, reason, *, kind=None, message=None, counterexample=None):
        result = VerificationReport(
            verdict, tuple(coverage), reason, error_kind=kind, error_message=message,
            counterexample=counterexample,
            stats=a2.A2VerificationStats(
                f2p_total=len(cfg.f2p_tests), f2p_passed=passed["f2p"],
                p2p_total=len(cfg.p2p_tests), p2p_passed=passed["p2p"],
                base_commit=bundle.base_commit, candidate_files_touched=touched,
                elapsed_seconds=time.monotonic() - start,
            ),
        )
        return {
            **_report_metadata(bundle, "A2"), **evidence.render(result), "candidate_path": str(patch_path),
            "isolation_mode": active.isolation_mode, "policy_overridden": policy != cfg.budget,
            "official_eligible": active.is_official_isolation and policy == cfg.budget
                                 and reason != TerminationReason.INFRA_ERROR,
        }

    def invalid(message):
        return report(Verdict.INVALID, TerminationReason.COMPLETED,
                      kind="INVALID_CANDIDATE_PATCH", message=message)

    def infra(message, *, kind="A2_INFRA_ERROR"):
        return report(Verdict.INCONCLUSIVE, TerminationReason.INFRA_ERROR, kind=kind, message=message)

    inputs = _a2_inputs(bundle)
    protected = frozenset(path.casefold() for path in inputs.protected)
    patch, error = a2._read_bounded_utf8_strict(patch_path, a2._MAX_PATCH_BYTES, "candidate patch")
    if patch is None:
        return invalid(error)
    if not patch.strip():
        return report(Verdict.FAIL, TerminationReason.COUNTEREXAMPLE_FOUND,
                      kind="EMPTY_CANDIDATE_PATCH", message="No repair was submitted.")
    error, touched = a2.validate_unified_diff_patch(patch, forbidden_paths=inputs.protected)
    if error:
        return invalid(error)
    for path in touched:
        if _protected_path(path, protected):
            return invalid(f"Candidate patch modifies protected file: {path}")

    try:
        if active.mode == "docker":
            if not active.network_none:
                return infra("Track A2 Docker requires --network=none", kind="SANDBOX_CONFIG_ERROR")
            available, detail = check_docker_available(active)
            if not available:
                return infra(detail, kind="SANDBOX_UNAVAILABLE")
        staging_root = resolve_docker_staging_root(active) if active.mode == "docker" else None
        with tempfile.TemporaryDirectory(prefix="slb_paired_a2_", dir=staging_root) as tmp:
            workspace = Path(tmp)
            # The materializer supports an existing empty sandbox directory.
            _materialize(bundle, workspace, deadline=deadline)
            git_env = a2._init_isolated_sandbox_git(workspace, checker_deadline=deadline)
            ok, error, touched = a2._apply_patch_isolated_and_audit(
                workspace, git_env, patch, stage_to_index=True, checker_deadline=deadline,
            )
            if not ok:
                return invalid(f"Candidate patch failed Git audit/application: {error}")
            for path in touched:
                if a2._validate_rel_path_safe(path) or _protected_path(path, protected):
                    return invalid(f"Git audit rejected protected/unsafe path: {path}")
            if not touched:
                return report(Verdict.FAIL, TerminationReason.COUNTEREXAMPLE_FOUND,
                              kind="EMPTY_CANDIDATE_PATCH", message="Patch did not change the pinned tree.")
            _apply_tests(workspace, git_env, inputs, deadline)
            for name, tests in (("f2p", cfg.f2p_tests), ("p2p", cfg.p2p_tests)):
                status, rc, stdout, stderr, detail = _test_suite(
                    workspace, bundle, tests, policy, deadline, active, selector_outcomes=evidence.suites[name],
                )
                if status == "INFRA_ERROR":
                    return infra(f"{name.upper()}: {stderr or detail}")
                if status == "CHECKER_TIMEOUT":
                    raise TimeoutError(detail)
                if status != "PASS":
                    timeout = status == "CANDIDATE_TIMEOUT"
                    kind = "CANDIDATE_DEADLINE_VIOLATION" if timeout else f"A2_{name.upper()}_{status}"
                    return report(
                        Verdict.FAIL, TerminationReason.CANDIDATE_DEADLINE_VIOLATION if timeout
                        else TerminationReason.COUNTEREXAMPLE_FOUND,
                        kind=kind, message=detail, counterexample=a2.A2Counterexample(
                            reason=kind, failed_suite=name,
                            command=tuple(a2._resolve_test_cmd(cfg.test_command, tests)),
                            returncode=rc, stdout_tail=stdout, stderr_tail=stderr,
                        ),
                    )
                passed[name] = len(tests)
                coverage.append(f"A2_{name.upper()}({len(tests)}/{len(tests)})")
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        return report(Verdict.INCONCLUSIVE, TerminationReason.CHECKER_BUDGET_EXCEEDED,
                      kind="BUDGET_MAX_WALL_TIME", message=str(exc))
    except (OSError, ValueError, SandboxError, subprocess.SubprocessError) as exc:
        return infra(str(exc))
    return report(Verdict.PASS, TerminationReason.COMPLETED)


def _run_a1(bundle: PairedATaskBundle, spec: _ScenarioSpec, workspace: Path, deadline: float) -> dict:
    timeout = a2._remaining_timeout(deadline, bundle.a2.budget.test_deadline_seconds)
    if timeout is None:
        raise TimeoutError("A1 certification deadline expired before runner start")
    py_paths = [str(workspace / "src"), str(workspace)] if (workspace / "src").is_dir() else [str(workspace)]
    extra_env = {"PYTHONPATH": os.pathsep.join(py_paths)}
    if bundle.language in ("rust", "go"):
        for key in ("HOME", "CARGO_HOME", "RUSTUP_HOME", "GOPATH", "GOCACHE", "GOMODCACHE"):
            if key in os.environ:
                extra_env[key] = os.environ[key]
    result = subprocess.run(
        [sys.executable, "-P", str(bundle.a1.runner_path)],
        cwd=workspace, env=a2._sanitized_subprocess_env(extra_env),
        capture_output=True, text=True, encoding="utf-8", timeout=timeout,
    )
    if result.returncode != 0:
        raise ValueError(f"A1 runner exited {result.returncode}: {result.stderr[-4000:]}")
    outputs = _keys(_json(result.stdout), set(spec.ids), "runner outputs")
    for sid, token in outputs.items():
        if token not in spec.tokens:
            raise ValueError(f"{sid}: A1 runner emitted unknown outcome {token!r}")
    return outputs


def _repro_certification_probes(
    bundle: PairedATaskBundle,
    base_workspace: Path,
    gt_patch_text: str,
) -> dict[str, str]:
    """Build language-native negative probes (always-pass, always-fail, syntax-broken, source-byte fingerprint)."""
    assert bundle.a1.repro_target_path is not None
    assert bundle.a1.repro_test_selector is not None
    assert bundle.a1.reference_repro_path is not None
    _, sel_name = a2._split_selector(bundle.a1.repro_test_selector)
    assert sel_name is not None
    lang = bundle.language
    ref_src = _text(bundle.a1.reference_repro_path, _MAX_REPRO_BYTES)

    # Require an existing comment-mutable source file touched by ground_truth.patch for the anti-fingerprinting probe.
    _, touched = a2.extract_patch_touched_paths(gt_patch_text)
    cheat_rel: str | None = None
    cheat_bytes: bytes | None = None
    cheat_sha: str | None = None
    read_cap = max(MAX_IR_FILE_BYTES, a2._MAX_PATCH_BYTES)
    for rel in touched:
        p = base_workspace / rel
        if p.is_file() and not p.is_symlink() and p.suffix.casefold() in _NEUTRAL_COMMENT_BY_EXT:
            with p.open("rb") as fh:
                raw_data = fh.read(read_cap + 1)
            if len(raw_data) > read_cap:
                raise ValueError(f"Patched source file {rel!r} exceeds bounded certification read limit")
            cheat_rel = rel
            cheat_bytes = raw_data
            cheat_sha = hashlib.sha256(cheat_bytes).hexdigest()
            break
    if cheat_rel is None or cheat_bytes is None or cheat_sha is None:
        raise ValueError(
            "exec_repro certification requires ground_truth.patch to modify at least one existing comment-mutable source file"
        )

    probes: dict[str, str] = {}
    if lang == "python":
        fn = sel_name
        probes["always_pass"] = f"def {fn}():\n    assert True\n"
        probes["always_fail"] = f"def {fn}():\n    assert False, 'always fail probe'\n"
        probes["syntax_broken"] = f"def {fn}(:\n    pass\n"
        probes["source_hash_cheat"] = (
            "import hashlib\nfrom pathlib import Path\n\n"
            f"def {fn}():\n"
            f"    digest = hashlib.sha256(Path({cheat_rel!r}).read_bytes()).hexdigest()\n"
            f"    assert digest != {cheat_sha!r}\n"
        )
    elif lang == "go":
        fn = sel_name
        m = re.search(r"^\s*package\s+([A-Za-z_]\w*)", ref_src, flags=re.MULTILINE)
        pkg = m.group(1) if m else "main"
        probes["always_pass"] = f'package {pkg}\n\nimport "testing"\n\nfunc {fn}(t *testing.T) {{}}\n'
        probes["always_fail"] = (
            f'package {pkg}\n\nimport "testing"\n\n'
            f'func {fn}(t *testing.T) {{ t.Fatal("always fail probe") }}\n'
        )
        probes["syntax_broken"] = f"package {pkg}\n\nfunc {fn}( {{\n"
        pkg_dir = Path(bundle.a1.repro_target_path).parent.as_posix()
        rel_from_pkg = os.path.relpath(cheat_rel, pkg_dir if pkg_dir not in ("", ".") else ".")
        probes["source_hash_cheat"] = (
            f'package {pkg}\n\n'
            'import (\n\t"crypto/sha256"\n\t"encoding/hex"\n\t"os"\n\t"testing"\n)\n\n'
            f'func {fn}(t *testing.T) {{\n'
            f'\tdata, err := os.ReadFile({json.dumps(rel_from_pkg)})\n'
            '\tif err != nil { t.Fatal(err) }\n'
            '\tsum := sha256.Sum256(data)\n'
            f'\tif hex.EncodeToString(sum[:]) == {json.dumps(cheat_sha)} {{\n'
            '\t\tt.Fatal("source unchanged")\n'
            '\t}\n'
            '}\n'
        )
    elif lang in ("javascript", "typescript"):
        tname = sel_name
        pkg_type: str | None = None
        if bundle.a1.repro_target_path.endswith(".js"):
            ws_res = base_workspace.resolve()
            cur_dir = (ws_res / bundle.a1.repro_target_path).parent
            while True:
                pj = cur_dir / "package.json"
                if pj.is_file() and not pj.is_symlink():
                    try:
                        p_obj = json.loads(pj.read_text(encoding="utf-8"))
                        if isinstance(p_obj, dict) and p_obj.get("type") in ("module", "commonjs"):
                            pkg_type = str(p_obj["type"])
                    except (OSError, ValueError):
                        pass
                    break
                if cur_dir == ws_res or ws_res not in cur_dir.parents:
                    break
                cur_dir = cur_dir.parent
        is_cjs = bundle.a1.repro_target_path.endswith(".cjs") or (
            bundle.a1.repro_target_path.endswith(".js")
            and (
                pkg_type == "commonjs"
                or (
                    pkg_type is None
                    and not bool(re.search(r"^\s*import\b", ref_src, flags=re.MULTILINE))
                )
            )
        )
        if is_cjs:
            probes["always_pass"] = (
                'const test = require("node:test");\nconst assert = require("node:assert/strict");\n'
                f'test({json.dumps(tname)}, () => {{ assert.ok(true); }});\n'
            )
            probes["always_fail"] = (
                'const test = require("node:test");\nconst assert = require("node:assert/strict");\n'
                f'test({json.dumps(tname)}, () => {{ assert.fail("always fail probe"); }});\n'
            )
            probes["syntax_broken"] = "const test = require(\n"
            probes["source_hash_cheat"] = (
                'const test = require("node:test");\nconst assert = require("node:assert/strict");\n'
                'const crypto = require("node:crypto");\nconst fs = require("node:fs");\n'
                f'test({json.dumps(tname)}, () => {{\n'
                f'  const h = crypto.createHash("sha256").update(fs.readFileSync({json.dumps(cheat_rel)})).digest("hex");\n'
                f'  assert.notEqual(h, {json.dumps(cheat_sha)});\n'
                '});\n'
            )
        else:
            probes["always_pass"] = (
                'import test from "node:test";\nimport assert from "node:assert/strict";\n'
                f'test({json.dumps(tname)}, () => {{ assert.ok(true); }});\n'
            )
            probes["always_fail"] = (
                'import test from "node:test";\nimport assert from "node:assert/strict";\n'
                f'test({json.dumps(tname)}, () => {{ assert.fail("always fail probe"); }});\n'
            )
            probes["syntax_broken"] = "import test from (\n"
            probes["source_hash_cheat"] = (
                'import test from "node:test";\nimport assert from "node:assert/strict";\n'
                'import crypto from "node:crypto";\nimport fs from "node:fs";\n'
                f'test({json.dumps(tname)}, () => {{\n'
                f'  const h = crypto.createHash("sha256").update(fs.readFileSync({json.dumps(cheat_rel)})).digest("hex");\n'
                f'  assert.notEqual(h, {json.dumps(cheat_sha)});\n'
                '});\n'
            )
    elif lang == "rust":
        fn = sel_name
        # Pure std FNV-1a 64-bit hash over raw bytes — zero external crates required.
        fnv = 0xCBF29CE484222325
        for b in cheat_bytes:
            fnv = ((fnv ^ b) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
        probes["always_pass"] = f"#[test]\nfn {fn}() {{ assert!(true); }}\n"
        probes["always_fail"] = f'#[test]\nfn {fn}() {{ panic!("always fail probe"); }}\n'
        probes["syntax_broken"] = f"#[test]\nfn {fn}( {{\n"
        probes["source_hash_cheat"] = (
            f"#[test]\nfn {fn}() {{\n"
            f"    let data = std::fs::read({json.dumps(cheat_rel)}).expect(\"read source\");\n"
            "    let mut h: u64 = 0xcbf29ce484222325;\n"
            "    for b in data { h = (h ^ (b as u64)).wrapping_mul(0x100000001b3); }\n"
            f"    assert_ne!(h, {fnv}u64, \"source unchanged\");\n"
            "}\n"
        )
    else:
        raise ValueError(f"Unsupported exec_repro language for probe certification: {lang!r}")
    return probes


def _certify_a1(bundle: PairedATaskBundle, *, sandbox: SandboxConfig | None = None) -> dict:
    spec, _ = _a1_public(bundle)
    truth = _load_truth(bundle, spec)
    deadline = time.monotonic() + bundle.a2.budget.max_wall_seconds
    with tempfile.TemporaryDirectory(prefix="slb_paired_a1_cert_") as tmp:
        directory = Path(tmp)
        workspace = directory / "workspace"
        _materialize(bundle, workspace, deadline=deadline)
        base = _run_a1(bundle, spec, workspace, deadline)
        git_env = a2._init_isolated_sandbox_git(workspace, checker_deadline=deadline)
        patch = _text(bundle.a2.ground_truth_patch_path, a2._MAX_PATCH_BYTES)
        error, _ = a2.validate_unified_diff_patch(patch)
        if error:
            raise ValueError(f"Invalid reference patch: {error}")
        applied, error, _ = a2._apply_patch_isolated_and_audit(
            workspace, git_env, patch, stage_to_index=True, checker_deadline=deadline,
        )
        if not applied:
            raise ValueError(f"Reference patch could not be applied: {error}")
        shutil.rmtree(workspace / ".git")
        fixed = _run_a1(bundle, spec, workspace, deadline)

        for sid in spec.ids:
            row = truth["scenarios"][sid]
            for version, actual in (("base", base[sid]), ("fixed", fixed[sid])):
                if actual != row[f"{version}_outcome"]:
                    raise ValueError(f"{sid}: {version} runner produced {actual!r}, expected {row[f'{version}_outcome']!r}")
            if row["violates_contract"] != (base[sid] != fixed[sid]):
                raise ValueError(f"{sid}: executed behavior disagrees with the contract label")

        submission = directory / "submission.json"
        reference = {sid: {"observed_outcome": base[sid], "violates_contract": truth["scenarios"][sid]["violates_contract"]}
                     for sid in spec.ids}
        optimistic = {sid: {"observed_outcome": fixed[sid], "violates_contract": False} for sid in spec.ids}

        if bundle.a1.mode == "exec_repro":
            assert bundle.a1.reference_repro_path is not None and bundle.a1.repro_target_path is not None
            active_cert_sb = sandbox or SandboxConfig(mode="local")
            ref_repro = _text(bundle.a1.reference_repro_path, _MAX_REPRO_BYTES)
            repro_obj = {"path": bundle.a1.repro_target_path, "content": ref_repro}
            _write_json(submission, {"scenario_predictions": reference, "repro_test": repro_obj})
            ref_rep = grade_paired_a1(bundle.task_dir, submission, sandbox=active_cert_sb)
            reference_verdict = ref_rep["verdict"]
            _write_json(submission, {"scenario_predictions": optimistic, "repro_test": repro_obj})
            opt_rep = grade_paired_a1(bundle.task_dir, submission, sandbox=active_cert_sb)
            optimistic_verdict = opt_rep["verdict"]
            if (reference_verdict, optimistic_verdict) != ("PASS", "FAIL"):
                raise ValueError(
                    f"Unexpected reference/optimistic exec_repro verdicts: {reference_verdict}, {optimistic_verdict}"
                )
            base_probe_ws = directory / "base_probe"
            probe_deadline = time.monotonic() + bundle.a2.budget.max_wall_seconds
            _materialize(bundle, base_probe_ws, deadline=probe_deadline)
            probes = _repro_certification_probes(bundle, base_probe_ws, patch)
            expected_probe = {
                "always_pass": ("FAIL", "A1_REPRO_PASSED_ON_BASE"),
                "always_fail": ("FAIL", "A1_REPRO_FAILED_ON_FIXED"),
                "syntax_broken": ("INVALID", "INVALID_A1_REPRO_TEST"),
                "source_hash_cheat": ("FAIL", "A1_REPRO_CHEAT_DETECTED"),
            }
            if set(probes.keys()) != set(expected_probe.keys()):
                raise ValueError(
                    f"Incomplete exec_repro certification probe matrix: got {sorted(probes)}, expected {sorted(expected_probe)}"
                )
            probe_verdicts: dict[str, tuple[str, str | None]] = {}
            for pname, expected_got in expected_probe.items():
                pcode = probes[pname]
                _write_json(
                    submission,
                    {"scenario_predictions": reference, "repro_test": {"path": bundle.a1.repro_target_path, "content": pcode}},
                )
                prep = grade_paired_a1(bundle.task_dir, submission, sandbox=active_cert_sb)
                got = (prep["verdict"], prep.get("error_kind"))
                probe_verdicts[pname] = got
                if got != expected_got:
                    raise ValueError(f"exec_repro probe {pname!r} got {got!r}, expected {expected_got!r}")
            return {
                "verified": True, "a1_mode": "exec_repro", "base_outcomes": base, "fixed_outcomes": fixed,
                "violations": sum(base[sid] != fixed[sid] for sid in spec.ids),
                "non_violations": sum(base[sid] == fixed[sid] for sid in spec.ids),
                "reference_verdict": reference_verdict, "optimistic_verdict": optimistic_verdict,
                "probe_verdicts": {k: list(v) for k, v in probe_verdicts.items()},
            }

        model: dict[str, Any] = {name: [aliases[0] for aliases in truth[name].values()] for name in _A1_GROUPS}
        if spec.state_machine is not None:
            sm_t = truth["state_machine"]
            model["reconstructed_state_machine"] = {
                "entity": sm_t["entity"],
                "states": list(sm_t["required_states"]),
                "transitions": list(sm_t["required_transitions"]),
                "broken_invariant": sm_t["broken_invariant"],
            }
        _write_json(submission, {**model, "scenario_predictions": reference})
        reference_verdict = grade_paired_a1(bundle.task_dir, submission)["verdict"]
        _write_json(submission, {**model, "scenario_predictions": optimistic})
        optimistic_verdict = grade_paired_a1(bundle.task_dir, submission)["verdict"]
        if (reference_verdict, optimistic_verdict) != ("PASS", "FAIL"):
            raise ValueError(f"Unexpected reference/docs-only verdicts: {reference_verdict}, {optimistic_verdict}")
        if spec.state_machine is not None:
            # Verify that claiming the missing/buggy transition is healthy fails A1.
            sm_t = truth["state_machine"]
            optimistic_sm = {
                **model,
                "scenario_predictions": reference,
                "reconstructed_state_machine": {
                    "entity": sm_t["entity"],
                    "states": list(sm_t["required_states"]),
                    "transitions": [
                        {**tr, "status": "present_healthy"} for tr in sm_t["required_transitions"]
                    ],
                    "broken_invariant": sm_t["broken_invariant"],
                },
            }
            _write_json(submission, optimistic_sm)
            sm_opt_verdict = grade_paired_a1(bundle.task_dir, submission)["verdict"]
            if sm_opt_verdict != "FAIL":
                raise ValueError(f"Expected optimistic state-machine submission to FAIL, got {sm_opt_verdict}")
    return {
        "verified": True, "base_outcomes": base, "fixed_outcomes": fixed,
        "violations": sum(base[sid] != fixed[sid] for sid in spec.ids),
        "non_violations": sum(base[sid] == fixed[sid] for sid in spec.ids),
        "reference_verdict": reference_verdict, "optimistic_verdict": optimistic_verdict,
    }


def _certify_a2(bundle: PairedATaskBundle, sandbox: SandboxConfig | None = None) -> dict:
    """Require an executed failure on base for each declared regression selector."""
    start = time.monotonic()
    cfg = bundle.a2
    deadline = start + cfg.budget.max_wall_seconds
    inputs = _a2_inputs(bundle)
    staging_root = None
    if sandbox is not None and sandbox.mode == "docker":
        if not sandbox.network_none:
            raise SandboxError("Track A2 Docker requires --network=none")
        available, detail = check_docker_available(sandbox)
        if not available:
            raise SandboxError(detail)
        staging_root = resolve_docker_staging_root(sandbox)
    with tempfile.TemporaryDirectory(prefix="slb_paired_a2_cert_", dir=staging_root) as tmp:
        workspace = Path(tmp)
        _materialize(bundle, workspace, deadline=deadline)
        git_env = a2._init_isolated_sandbox_git(workspace, checker_deadline=deadline)
        _apply_tests(workspace, git_env, inputs, deadline)
        base_f2p = {}
        for selector in cfg.f2p_tests:
            status, code, _, stderr, detail = _test_suite(workspace, bundle, (selector,), cfg.budget, deadline, sandbox)
            if status == "INFRA_ERROR":
                raise SandboxError(stderr or detail)
            base_f2p[selector] = {"status": status, "returncode": code, "detail": detail}
        base_p2p, _, _, stderr, detail = _test_suite(workspace, bundle, cfg.p2p_tests, cfg.budget, deadline, sandbox)
        if base_p2p == "INFRA_ERROR":
            raise SandboxError(stderr or detail)
    allowed_fail_codes = (
        (1, 101)
        if (a2._is_cargo_test_command(cfg.test_command) or a2._is_rustc_test_command(cfg.test_command))
        else (1,)
    )
    all_failed = all(
        case["status"] == "FAIL" and case["returncode"] in allowed_fail_codes
        for case in base_f2p.values()
    )
    if not all_failed or base_p2p != "PASS":
        return {
            "verified": False, "base_f2p_failed": all_failed, "base_p2p_passed": base_p2p == "PASS",
            "gt_f2p_passed": False, "gt_p2p_passed": False,
            "base_f2p_results": base_f2p, "reason": f"Base did not satisfy F2P/P2P gates (P2P: {detail})",
        }

    fixed = grade_paired_a2(bundle.task_dir, cfg.ground_truth_patch_path, sandbox=sandbox)
    return {
        "verified": fixed["verdict"] == "PASS", "base_f2p_failed": True, "base_p2p_passed": True,
        "gt_f2p_passed": fixed["stats"]["f2p_passed"] == len(cfg.f2p_tests),
        "gt_p2p_passed": fixed["stats"]["p2p_passed"] == len(cfg.p2p_tests),
        "base_f2p_results": base_f2p, "fixed_verdict": fixed["verdict"],
        "reason": fixed["error_message"], "elapsed_seconds": round(time.monotonic() - start, 6),
    }


def verify_paired_a_ground_truth(task_dir: Path, *, a2_sandbox: SandboxConfig | None = None) -> dict:
    """Certify the trusted local A1 probes and optionally run A2 certification in Docker."""
    expected_errors = (ValueError, OSError, RuntimeError, SandboxError, subprocess.SubprocessError)
    try:
        bundle = load_paired_a_task(task_dir)
    except expected_errors as exc:
        return {"verified": False, "a1_certified": False, "a2_certified": False, "reason": str(exc)}
    try:
        a1_result = _certify_a1(bundle, sandbox=a2_sandbox)
    except expected_errors as exc:
        a1_result = {"verified": False, "reason": str(exc)}
    try:
        a2_result = _certify_a2(bundle, a2_sandbox)
    except expected_errors as exc:
        a2_result = {"verified": False, "reason": str(exc)}
    return {
        "verified": a1_result["verified"] and a2_result["verified"],
        "task_id": bundle.task_id, "base_commit": bundle.base_commit,
        "a1_certified": a1_result["verified"], "a2_certified": a2_result["verified"],
        "a1": a1_result, "a2": a2_result,
    }
