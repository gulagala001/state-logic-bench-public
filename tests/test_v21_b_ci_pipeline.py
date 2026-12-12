"""Exercise the CI design task through exported files and the real worker grader."""

import ast
import json
import re
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


TASK_ID = "b21_ci_pipeline_concurrency_engine"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
SCHEDULER = TASK / "references" / "reference_event_scheduler.py"
RECONCILER = TASK / "references" / "reference_reconciler.py"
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
    # Require real checks even after another gate has already reported a failure.
    for name, gate in gates.items():
        assert gate["checks_run"] > 0, (name, gate)
        if gate["passed"]:
            assert gate["failure"] is gate["counterexample"] is None, (name, gate)
        else:
            assert isinstance(gate["failure"], str) and gate["failure"].strip(), (name, gate)
            example = gate["counterexample"]
            assert example and example.get("scenario"), (name, gate)
            assert isinstance(example.get("trace"), list) and example["trace"], (name, gate)
    assert report["coverage"] == [f"SAMPLED({gates[FUZZ]['checks_run']})"]
    return gates


@pytest.mark.parametrize("reference", [SCHEDULER, RECONCILER], ids=lambda path: path.stem)
def test_both_architectures_pass_every_gate(reference):
    report = grade_design_kernel_task(TASK, reference)
    gates = _gates(report, "PASS")
    assert all(gate["passed"] for gate in gates.values())
    assert gates[FUZZ]["checks_run"] == 20
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"
    assert report["counterexample"] is None


def test_public_export_is_exact_and_excludes_private_files(tmp_path):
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
    private = json.loads((TASK / "task.json").read_bytes())
    public_keys = {
        "task_format", "task_id", "track", "origin_date", "family", "tier", "quadrant", "max_wall_seconds",
    }
    assert public == {**{name: private[name] for name in public_keys}, "files": files}
    assert public["task_id"] == TASK_ID and public["track"] == "B"
    assert manifest == {**public, "export_dir": str(dest)}
    for file in dest.iterdir():
        assert not re.search(rb"private_anchor|design_kernel_spec|reference_\w+|gate[1-4]_", file.read_bytes())


def test_brief_describes_outcomes_not_a_coordination_recipe():
    prompt = (TASK / "prompt.md").read_text(encoding="utf-8").lower()
    assert len(prompt.splitlines()) <= 32
    assert not re.search(r"^\s*\|.*\||```|transition (?:matrix|table)|\bstates\s*[:=]", prompt, re.M)
    assert not re.search(
        r"reference_\w+|gate[1-4]|verifier|case_seed|"
        r"dependency-order|preemption-winding-down|cache-singleflight|late-cancelled-result|"
        r"approval-with-parallel-work|silent-runner-recovery|"
        r"\b(?:\d+(?:\.\d+)?|one|two|three|five|ten|thirty|sixty)[ -]*"
        r"(?:ms|seconds?|minutes?|ticks?|retries|attempts|seeds?)\b|"
        r"generation counter|epoch token|heapq|event mailbox|tick reconciler|asyncio\.lock|tombstone",
        prompt,
    )
    for concern in ("dag", "runner", "approval", "artifact", "cancel", "drain", "transient"):
        assert concern in prompt
    artifact_paragraph = next(line for line in prompt.splitlines() if line.startswith("**artifacts.**"))
    assert all(anchor in artifact_paragraph for anchor in ("cache key", "abandoned", "replacement", "exited"))


_RECORDS = {
    "JobSpec": "job_id depends_on concurrency_group cancel_in_progress cache_key needs_approval",
    "PipelineTrigger": "time_s trigger_id run_id jobs",
    "OperatorCommand": "time_s cmd_id kind run_id job_id approved",
    "RunnerEvent": "time_s exec_id kind artifact error",
}
_PROTOCOLS = {
    "WorldBackend": "max_concurrent_runners now start_runner stop_runner emit_pipeline_state",
    "PipelineController": "__init__ on_trigger on_operator_command on_runner_event on_clock_tick",
}


def _is_docstring(node):
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def _is_stub(node):
    return _is_docstring(node) or isinstance(node, ast.Pass) or (
        isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and node.value.value is Ellipsis
    )


def test_thin_contract_has_only_frozen_world_records_and_protocol_stubs():
    tree = ast.parse((TASK / "contract.py").read_bytes())
    assert all(isinstance(node, (ast.ClassDef, ast.Import, ast.ImportFrom)) or _is_docstring(node)
               for node in tree.body)
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    assert {cls.name for cls in classes} == _RECORDS.keys() | _PROTOCOLS.keys()
    assert len(classes) == len(_RECORDS) + len(_PROTOCOLS)
    for cls in classes:
        members = [node for node in cls.body if not _is_docstring(node)]
        if cls.name in _RECORDS:
            assert not cls.bases and not cls.keywords
            assert [ast.unparse(d) for d in cls.decorator_list] == ["dataclass(frozen=True)"]
            assert all(isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) for node in members)
            assert [node.target.id for node in members] == _RECORDS[cls.name].split()
            for field in members:
                if field.value is not None:
                    ast.literal_eval(field.value)  # Defaults may be literals, not executable logic.
        else:
            assert [ast.unparse(base) for base in cls.bases] == ["Protocol"]
            assert not cls.decorator_list and not cls.keywords
            assert all(isinstance(node, ast.FunctionDef) for node in members)
            names = [node.name for node in members]
            assert len(names) == len(set(names)) and set(names) == set(_PROTOCOLS[cls.name].split())
            for method in members:
                assert method.returns is not None and all(_is_stub(node) for node in method.body), method.name
                assert [ast.unparse(d) for d in method.decorator_list] == (
                    ["property"] if method.name == "max_concurrent_runners" else []
                )


# Derive small faulty submissions from one working design. Only candidate
# construction uses these implementation details; assertions use the grader's
# report about public snapshots and physical I/O. Guard against silently
# grading an unmodified candidate when the reference changes.
_NO_DAG_CHECK = (
    ("elif job.dependencies_left:", "elif False:  # treat a job as ready before its predecessors finish"),
)


def _release_on_stop(kind, attribute):
    # Typical accounting bug: stop request releases one kind of lease early,
    # even though the execution still holds its slot and any other lease.
    return (
        ("                self._world.stop_runner(job.exec_id)\n",
         "                self._world.stop_runner(job.exec_id)\n"
         f"                resource = ({kind!r}, job.{attribute})\n"
         "                if self._owners.pop(resource, None) is not None:\n"
         "                    for waiter in self._blocked.pop(resource, ()):\n"
         "                        waiter.blocker = None\n"
         "                        self._to_check[waiter] = None\n"),
        ("            del self._owners[resource]\n",
         "            if self._owners.get(resource) == exec_id:\n"
         "                del self._owners[resource]\n"),
    )


_EARLY_GROUP_RELEASE = _release_on_stop("group", "group")
_EARLY_CACHE_RELEASE = _release_on_stop("cache", "cache_key")
# Inverse of early release: guard winding-down builders, but not live healthy ones.
_DUPLICATE_HEALTHY_BUILD = (
    ("            if resource in self._owners:\n",
     "            if resource in self._owners and (resource[0] != 'cache'\n"
     "                    or self._executions[self._owners[resource]].stopping):\n"),
)
_STALE_RESULT = (
    ("        if attempt.stopping:\n            if event.kind != \"stopped\":\n",
     "        if attempt.stopping:\n"
     "            if event.kind == 'completed':\n"
     "                # The status publisher lacks the runner lifecycle guard.\n"
     "                self._set_status(attempt.job, 'succeeded', event.artifact)\n"
     "                self._publish()\n"
     "            if event.kind != \"stopped\":\n"),
)
_APPROVAL_SERIALIZES_POOL = (
    ("elif self._launchable and len(self._executions) < self._world.max_concurrent_runners:",
     "elif self._launchable and len(self._executions) < (\n"
     "                    1 if any(job.approval_pending for jobs in self._open_runs.values()\n"
     "                             for job in jobs.values())\n"
     "                    else self._world.max_concurrent_runners):"),
)
_NO_REAPER = (("IDLE_TIMEOUT_S = 120.0", "IDLE_TIMEOUT_S = float('inf')"),)


def _mutant(tmp_path, edits):
    source = SCHEDULER.read_text(encoding="utf-8")
    for before, after in edits:
        assert before != after and source.count(before) == 1, before
        source = source.replace(before, after, 1)
    path = tmp_path / "solution.py"
    path.write_text(source, encoding="utf-8")
    return path


_DAG_DETAIL = "DAG dependency not successful"
_GROUP_DETAIL = "concurrency group overlap (including winding down)"
_CACHE_DETAIL = "cache key overlap (including winding down)"
_STALE_DETAIL = "late artifact from a cancelled or retired runner reached the snapshot"
_APPROVAL_DETAIL = "approval wait blocked unrelated eligible work"
_SILENCE_DETAIL = "silent runner never reaped"


@pytest.mark.parametrize(("edits", "primary", "failures"), [
    pytest.param(_NO_DAG_CHECK, SAFETY, {
        SAFETY: ("dependency-order", f"{_DAG_DETAIL} for ('verify', 'package')"),
        USABILITY: ("approval-with-parallel-work", f"{_DAG_DETAIL} for ('release', 'index')"),
        HEALING: ("retry-then-fatal-branch", f"{_DAG_DETAIL} for ('ci', 'test')"),
        FUZZ: ("interleaving-01", _DAG_DETAIL),
    }, id="launch-before-prerequisites"),
    pytest.param(_EARLY_GROUP_RELEASE, SAFETY, {
        SAFETY: ("preemption-winding-down", f"{_GROUP_DETAIL}: 'production'"),
        FUZZ: ("interleaving-01", _GROUP_DETAIL),
    }, id="release-group-on-stop-request"),
    pytest.param(_DUPLICATE_HEALTHY_BUILD, SAFETY, {
        SAFETY: ("cache-singleflight", f"{_CACHE_DETAIL}: 'compiler/linux/rev-A'"),
        FUZZ: ("interleaving-01", _CACHE_DETAIL),
    }, id="duplicate-healthy-cache-build"),
    pytest.param(_EARLY_CACHE_RELEASE, SAFETY, {
        SAFETY: ("cache-singleflight", f"{_CACHE_DETAIL}: 'compiler/linux/rev-A'"),
    }, id="release-cache-key-on-stop-request"),
    pytest.param(_STALE_RESULT, SAFETY, {
        SAFETY: ("cache-singleflight", _STALE_DETAIL),
        HEALING: ("silent-runner-recovery", _STALE_DETAIL),
        FUZZ: ("interleaving-01", _STALE_DETAIL),
    }, id="publish-obsolete-artifact"),
    pytest.param(_APPROVAL_SERIALIZES_POOL, USABILITY, {
        USABILITY: ("approval-with-parallel-work", _APPROVAL_DETAIL),
        FUZZ: ("interleaving-01", "no execution for eligible job ('cache-"),
    }, id="approval-serializes-unrelated-work"),
    pytest.param(_NO_REAPER, HEALING, {
        HEALING: ("silent-runner-recovery", _SILENCE_DETAIL),
        FUZZ: ("interleaving-01", _SILENCE_DETAIL),
    }, id="never-reap-silent-runner"),
])
def test_mutant_is_rejected_with_the_expected_behavioral_evidence(tmp_path, edits, primary, failures):
    report = grade_design_kernel_task(TASK, _mutant(tmp_path, edits))
    gates = _gates(report, "FAIL")
    assert {name for name, gate in gates.items() if not gate["passed"]} == failures.keys(), report
    for name, (scenario, detail) in failures.items():
        result = gates[name]
        assert result["counterexample"]["scenario"] == scenario, (name, result)
        if name == FUZZ:
            # Fuzz details may contain randomized run, group, or cache labels.
            assert result["failure"].startswith(detail), (name, result)
        else:
            assert result["failure"] == detail, (name, result)
    assert report["counterexample"] == {**gates[primary]["counterexample"], "gate": primary}
    assert report["error_message"] == gates[primary]["failure"]


def test_fuzz_counterexample_is_reproducible_through_grader(tmp_path):
    candidate = _mutant(tmp_path, _STALE_RESULT)

    def run(seed):
        report = grade_design_kernel_task(TASK, candidate, seed=seed)
        assert report["stats"]["seed"] == seed
        fuzz = _gates(report, "FAIL")[FUZZ]
        assert not fuzz["passed"] and fuzz["failure"] == _STALE_DETAIL, fuzz
        return fuzz

    first = run(71)
    assert first == run(71)
    other = run(92)
    assert first["counterexample"]["case_seed"] != other["counterexample"]["case_seed"]
    assert first["counterexample"]["trace"] != other["counterexample"]["trace"]
