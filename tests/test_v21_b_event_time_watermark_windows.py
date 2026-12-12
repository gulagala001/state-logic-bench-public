"""Exercise the public export and real worker with independent designs and faults."""

import ast
import json
import re
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


TASK_ID = "b21_event_time_watermark_windows"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
FRONTIERS = TASK / "references" / "reference_source_frontiers.py"
BARRIERS = TASK / "references" / "reference_epoch_barriers.py"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


def _gates(report, verdict):
    assert report["verdict"] == verdict, report
    assert report["official_eligible"] is False
    assert (report["score"], report["termination_reason"], report["error_kind"]) == {
        "PASS": (1, "COMPLETED", None),
        "FAIL": (0, "COUNTEREXAMPLE_FOUND", "GATE_FAILED"),
    }[verdict], report
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for name, gate in gates.items():
        assert gate["checks_run"] > 0, (name, gate)
        if gate["passed"]:
            assert gate["failure"] is gate["counterexample"] is None, (name, gate)
        else:
            assert gate["failure"], (name, gate)
            example = gate["counterexample"]
            assert example["scenario"] and example["trace"], (name, gate)
            assert example["trace"][0] == [0, "start", example["window_width_ms"]]
    assert report["coverage"] == [f"SAMPLED({gates[FUZZ]['checks_run']})"]
    return gates


@pytest.mark.parametrize("reference", [FRONTIERS, BARRIERS], ids=lambda path: path.stem)
@pytest.mark.parametrize("seed", [20261124, 71])
def test_both_architectures_pass_every_gate(reference, seed):
    report = grade_design_kernel_task(TASK, reference, seed=seed)
    gates = _gates(report, "PASS")
    assert all(gate["passed"] for gate in gates.values())
    assert gates[FUZZ]["checks_run"] == 20
    assert report["stats"]["seed"] == seed
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    assert report["counterexample"] is None


def test_public_export_contains_exactly_the_brief_contract_starter_and_manifest(tmp_path):
    manifest = export_design_kernel_task(TASK, tmp_path)
    dest = tmp_path / TASK_ID
    files = {"prompt": "prompt.md", "contract": "contract.py", "solution": "solution.py"}
    assert set(tmp_path.iterdir()) == {dest}
    assert {file.name for file in dest.iterdir()} == {"task_public.json", *files.values()}
    for name in files.values():
        source = TASK / ("solution_starter.py" if name == "solution.py" else name)
        file = dest / name
        assert file.is_file() and not file.is_symlink()
        assert file.read_bytes() == source.read_bytes()
    public = json.loads((dest / "task_public.json").read_bytes())
    assert public == {
        "task_format": "v2_design_kernel", "task_id": TASK_ID, "track": "B", "origin_date": "2026-11-26",
        "family": "event_time_watermark_windows", "tier": 3, "quadrant": "distributed_physical_control",
        "max_wall_seconds": 60.0, "files": files,
    }
    assert manifest == {**public, "export_dir": str(dest)}
    for file in dest.iterdir():
        assert not re.search(
            rb"private_anchor|design_kernel_spec|reference_\w+|gate[1-4]_|case_seed|FLINK-40504",
            file.read_bytes(),
        )


def test_prompt_states_outcomes_not_a_recipe():
    prompt = (TASK / "prompt.md").read_text(encoding="utf-8").lower()
    assert len(prompt.split()) <= 400
    assert not re.search(r"^\s*\|.*\||```|transition (?:matrix|table)|\bstates\s*[:=]", prompt, re.M)
    assert not re.search(
        r"per-source watermark|epoch barrier|tombstone|high-water mark|minimum watermark|"
        r"\b(?:\d[\d,_]*|one|two|three|five|ten|thirty|sixty)[ -]*(?:ms|seconds?|minutes?|ticks?|seeds?)\b",
        prompt,
    )
    for concern in ("checkpoint", "out-of-order", "idle", "disconnect", "backlog", "late", "exactly once"):
        assert concern in prompt


_RECORDS = {"Event": "source_id event_id event_time_ms value", "SourceSignal": "source_id progress_ms idle"}
_PROTOCOLS = {
    "WorldBackend": "window_width_ms now_ms emit_window_result emit_late_event",
    "WindowController": "__init__ on_source_change on_source_signal on_event on_clock_tick",
}


def _is_docstring(node):
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def test_contract_is_only_immutable_inputs_and_observable_ports():
    tree = ast.parse((TASK / "contract.py").read_bytes())
    assert all(isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef)) or _is_docstring(node)
               for node in tree.body)
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    assert {cls.name for cls in classes} == _RECORDS.keys() | _PROTOCOLS.keys()
    assert len(classes) == len(_RECORDS) + len(_PROTOCOLS)
    for cls in classes:
        body = [node for node in cls.body if not _is_docstring(node)]
        if cls.name in _RECORDS:
            assert not cls.bases and not cls.keywords
            assert [ast.unparse(d) for d in cls.decorator_list] == ["dataclass(frozen=True)"]
            assert all(isinstance(field, ast.AnnAssign) and isinstance(field.target, ast.Name) for field in body)
            assert [field.target.id for field in body] == _RECORDS[cls.name].split()
            for field in body:
                if field.value is not None:
                    ast.literal_eval(field.value)
        else:
            assert [ast.unparse(base) for base in cls.bases] == ["Protocol"]
            assert not cls.decorator_list and not cls.keywords
            names = []
            for member in body:
                if isinstance(member, ast.AnnAssign):
                    assert cls.name == "WorldBackend" and isinstance(member.target, ast.Name) and member.value is None
                    names.append(member.target.id)
                else:
                    assert isinstance(member, ast.FunctionDef) and not member.decorator_list
                    names.append(member.name)
                    statements = [node for node in member.body if not _is_docstring(node)]
                    assert len(statements) == 1 and ast.unparse(statements[0]) == "..."
            assert names == _PROTOCOLS[cls.name].split()


# Only candidate construction depends on reference internals. The assertions
# grade the resulting submissions through public inputs and sink evidence.
_ADVANCE = "        cut = min(progress) // self._width * self._width\n"
_LATE = "        if self._sealed_before is not None and start < self._sealed_before:\n"
_HEAR = "        self._hear(reader)\n        key = (event.source_id, event.event_id)\n"
_OUT = "            self._world.emit_window_result(start, count, total)\n"
_ROW_START = "        start = event.event_time_ms // self._width * self._width\n"
_EARLY_SEAL = (
    ("        if not progress or None in progress:\n", "        if not any(point is not None for point in progress):\n"),
    (_ADVANCE, "        cut = max(point for point in progress if point is not None) // self._width * self._width\n"),
)
_NO_IDLE_HINT = (("        if signal.idle:\n            reader.idle()\n", "        if signal.idle:\n            pass\n"),)
_NO_TIMEOUT = (("SILENCE_MS = 30_000", "SILENCE_MS = float('inf')"),)
_CLOCK_FALLBACK = ((
    "        if not progress or None in progress:\n",
    "        if not progress:\n            progress = [self._world.now_ms()]\n"
    "        if None in progress:\n",
),)
_DOUBLE_EMIT = ((_OUT, _OUT + _OUT),)
_DROP_DISORDER = ((
    _ROW_START, _ROW_START + "        if (reader.checkpoint is not None and event.event_time_ms < reader.checkpoint\n"
    "                and (self._sealed_before is None or start >= self._sealed_before)):\n"
    "            return  # mistake local progress for final closure\n",
),)
_CORRUPT_SEALED = ((_LATE, "        if False:  # let backlog enter the sealed interval\n"),)
_NEVER_REJOIN = (("        reader.participating = True\n", "        # renewing receipt time doesn't restore participation\n"),)
_REJOIN_AFTER_DEDUP = ((
    _HEAR + "        if key in self._seen:\n            return\n",
    "        key = (event.source_id, event.event_id)\n"
    "        if key in self._seen:\n            return\n"
    "        self._hear(reader)\n",
),)
_REUSE_PRE_IDLE_PROGRESS = ((
    "        self.checkpoint = None\n", "        # keep stale progress for the next activation\n",
),)
_GLOBAL_IDS = (("key = (event.source_id, event.event_id)", "key = event.event_id"),)
_ROUND_TOWARD_ZERO = ((_ROW_START, "        start = int(event.event_time_ms / self._width) * self._width\n"),)


def _mutant(tmp_path, edits):
    source = FRONTIERS.read_text(encoding="utf-8")
    for before, after in edits:
        assert before != after and source.count(before) == 1, before
        source = source.replace(before, after, 1)
    path = tmp_path / "solution.py"
    path.write_text(source, encoding="utf-8")
    return path


_AHEAD = "sealed a window ahead of supported event-time progress"


@pytest.mark.parametrize(("edits", "primary", "scenario", "detail"), [
    pytest.param(_EARLY_SEAL, SAFETY, "healthy-slow-reader", _AHEAD, id="fastest-source-seals"),
    pytest.param(_CLOCK_FALLBACK, SAFETY, "arrival-clock-is-not-event-time", _AHEAD, id="use-arrival-time-when-idle"),
    pytest.param(_DOUBLE_EMIT, SAFETY, "healthy-slow-reader", "emitted a sealed window again", id="double-publish"),
    pytest.param(_CORRUPT_SEALED, SAFETY, "finality-and-empty-intervals",
                 "a delivery to an already sealed interval was not routed late", id="accept-late-into-sealed-window"),
    pytest.param(_DROP_DISORDER, USABILITY, "distinct-out-of-order-readings", "window 0 lost, duplicated, or changed",
                 id="mistake-local-checkpoint-for-finality"),
    pytest.param(_NO_IDLE_HINT, USABILITY, "explicit-idleness-and-removal", "ready window 900 never emitted",
                 id="ignore-explicit-idleness"),
    pytest.param(_GLOBAL_IDS, USABILITY, "distinct-out-of-order-readings", "window 0 lost, duplicated, or changed",
                 id="dedup-across-partitions"),
    pytest.param(_NEVER_REJOIN, HEALING, "reactivate-at-unchanged-checkpoint", _AHEAD, id="never-reactivate"),
    pytest.param(_REJOIN_AFTER_DEDUP, HEALING, "reactivate-on-retry", _AHEAD, id="retry-does-not-reactivate"),
    pytest.param(_REUSE_PRE_IDLE_PROGRESS, HEALING, "reactivate-on-retry", _AHEAD, id="reuse-pre-idle-progress"),
    pytest.param(_NO_TIMEOUT, HEALING, "silent-source-then-reconnect", "silent source held a ready window indefinitely",
                 id="silent-partition-deadlock"),
    pytest.param(_ROUND_TOWARD_ZERO, FUZZ, "interleaving-", "", id="misbucket-pre-epoch-readings"),
])
def test_realistic_mutations_fail_at_the_right_gates(tmp_path, edits, primary, scenario, detail):
    report = grade_design_kernel_task(TASK, _mutant(tmp_path, edits))
    gates = _gates(report, "FAIL")
    assert next(name for name in GATES if not gates[name]["passed"]) == primary, report
    gate = gates[primary]
    example = gate["counterexample"]
    if primary == FUZZ:
        assert example["scenario"].startswith(scenario)
        assert any(piece in gate["failure"] for piece in (
            "never emitted", "changed accepted readings", "held a ready window indefinitely",
        )), gate
    else:
        assert example["scenario"] == scenario
        assert gate["failure"].startswith(detail)
    assert report["counterexample"] == {**example, "gate": primary}
    assert report["error_message"] == gate["failure"]


def test_fuzz_counterexample_replays_with_the_same_seed(tmp_path):
    candidate = _mutant(tmp_path, _ROUND_TOWARD_ZERO)

    def run(seed):
        report = grade_design_kernel_task(TASK, candidate, seed=seed)
        assert report["stats"]["seed"] == seed
        gates = _gates(report, "FAIL")
        assert all(gates[name]["passed"] for name in (SAFETY, USABILITY, HEALING))
        assert not gates[FUZZ]["passed"]
        return gates[FUZZ]

    first = run(71)
    assert first == run(71)
    other = run(92)
    assert first["counterexample"]["case_seed"] != other["counterexample"]["case_seed"]
    assert first["counterexample"]["trace"] != other["counterexample"]["trace"]
