"""Certify the public download task with isolated, single-file submissions."""

import ast
import json
import re
from pathlib import Path

import pytest

from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


TASK_ID = "b21_resumable_download_manager"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
SCHEDULER = TASK / "references/reference_priority_scheduler.py"
RECONCILER = TASK / "references/reference_reconciler.py"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


def _gates(report, verdict):
    assert report["verdict"] == verdict, report
    assert report["official_eligible"] is False
    assert (report["score"], report["termination_reason"]) == {
        "PASS": (1, "COMPLETED"), "FAIL": (0, "COUNTEREXAMPLE_FOUND"),
    }[verdict]
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    for result in gates.values():
        assert result["checks_run"] > 0
        if result["passed"]:
            assert result["failure"] is None and result["counterexample"] is None
        else:
            assert result["failure"]
            assert result["counterexample"]["scenario"] and result["counterexample"]["trace"]
    return gates


@pytest.mark.parametrize("reference", [SCHEDULER, RECONCILER], ids=["event-scheduler", "tick-reconciler"])
def test_both_architectures_pass_all_four_gates(reference):
    report = grade_design_kernel_task(TASK, reference)
    gates = _gates(report, "PASS")
    assert all(result["passed"] for result in gates.values())
    assert gates[FUZZ]["checks_run"] == 20
    assert report["coverage"] == ["SAMPLED(20)"]
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"


def test_clean_allowlisted_export(tmp_path):
    manifest = export_design_kernel_task(TASK, tmp_path)
    dest = tmp_path / TASK_ID
    assert Path(manifest["export_dir"]) == dest
    assert {p.name for p in tmp_path.iterdir()} == {TASK_ID}
    files = {"contract": "contract.py", "prompt": "prompt.md", "solution": "solution.py"}
    assert {p.name for p in dest.iterdir()} == {"task_public.json", *files.values()}
    for name in files.values():
        source = TASK / ("solution_starter.py" if name == "solution.py" else name)
        assert (dest / name).read_bytes() == source.read_bytes()
    public = json.loads((dest / "task_public.json").read_text(encoding="utf-8"))
    private = json.loads((TASK / "task.json").read_text(encoding="utf-8"))
    assert public == {**{k: v for k, v in private.items() if k not in {"design_kernel_spec", "private_anchor"}},
                      "files": files}
    for file in dest.iterdir():
        assert not re.search(r"reference_(?:priority_scheduler|reconciler)|gate[1-4]_|case_seed",
                             file.read_text(encoding="utf-8"))
    with pytest.raises(FileExistsError):
        export_design_kernel_task(TASK, tmp_path)


def test_brief_leaves_the_mechanism_open():
    prompt = (TASK / "prompt.md").read_text(encoding="utf-8").lower()
    assert len(prompt.splitlines()) <= 30
    assert not re.search(r"^\s*\|.*\|\s*$|```|transition (?:matrix|table)", prompt, re.M)
    assert not re.search(
        r"gate[1-4]_|reference_\w+|verifier|case_seed|\d+[- ]seeds?|"
        r"\b\d+(?:\.\d+)?\s*(?:ms|s\b|seconds?|minutes?|retries|attempts)|"
        r"heappush|priority queue|retry queue|desired allocation|generation counter|epoch token",
        prompt,
    )
    for concern in ("cmd_id", "high", "pause", "resume", "cancel", "transient", "permanent", "disk", "offset"):
        assert concern in prompt


def test_contract_contains_only_world_ports_and_immutable_records():
    tree = ast.parse((TASK / "contract.py").read_text(encoding="utf-8"))
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    fields = {
        "UserCommand": "time_s cmd_id kind download_id total_bytes priority resumable",
        "TransferEvent": "time_s stream_id kind bytes_received offset error permanent",
        "EnvironmentEvent": "time_s kind available_disk_bytes network_online",
    }
    methods = {
        "WorldBackend": "now max_concurrent_streams available_disk_bytes start_stream stop_stream "
                        "discard_partial emit_status",
        "DownloadManager": "__init__ on_user_command on_transfer_event on_environment_event on_clock_tick",
    }
    assert classes.keys() == fields.keys() | methods.keys()
    assert not any(isinstance(n, (ast.FunctionDef, ast.Assign, ast.AnnAssign)) for n in tree.body)
    for name, expected in fields.items():
        cls = classes[name]
        assert [n.target.id for n in cls.body if isinstance(n, ast.AnnAssign)] == expected.split()
        assert not any(isinstance(n, ast.FunctionDef) for n in cls.body)
        assert [ast.unparse(d) for d in cls.decorator_list] == ["dataclass(frozen=True)"]
    for name, expected in methods.items():
        cls = classes[name]
        assert [ast.unparse(base) for base in cls.bases] == ["Protocol"]
        assert {n.name for n in cls.body if isinstance(n, ast.FunctionDef)} == set(expected.split())
        for method in cls.body:
            if isinstance(method, ast.FunctionDef):
                assert all(isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
                           and (isinstance(n.value.value, str) or n.value.value is Ellipsis)
                           for n in method.body)


# Each fault makes a small change to a real implementation. Nothing in
# the verifier is patched or introspected; the mutant is staged exactly
# like a submitted solution. These snippets are private, not fixtures for
# any required internal design.
def _mutant(tmp_path, replacements):
    code = SCHEDULER.read_text(encoding="utf-8")
    for before, after in replacements:
        assert code.count(before) == 1, before
        code = code.replace(before, after)
    path = tmp_path / "solution.py"
    path.write_text(code, encoding="utf-8")
    return path


OVERBOOK = (("len(self.streams) >= self.world.max_concurrent_streams",
             "len(self.streams) > self.world.max_concurrent_streams"),)
RESET_OFFSET = (("self.world.start_stream(d, j.progress)", "self.world.start_stream(d, 0)"),)
ACCEPT_LATE = (
    ("self.streams = {}", "self.streams = {}\n        self.retired = {}"),
    ("self.streams.pop(job.stream)", "self.retired[job.stream] = self.streams.pop(job.stream)"),
    ("        if name is None:\n            return\n        job = self.jobs[name]",
     "        if name is None:\n"
     "            name = self.retired.get(event.stream_id)\n"
     "            if name and self.jobs[name].outcome == 'cancelled' and event.kind == 'chunk':\n"
     "                self.jobs[name].progress = event.offset + event.bytes_received\n"
     "                self._publish()\n"
     "            return\n"
     "        job = self.jobs[name]"),
)
LEAK_PARTIAL = (("                self._discard(name)\n                job.outcome = \"cancelled\"",
                 "                job.outcome = \"cancelled\""),)
NO_PREEMPTION = (("if job.priority != \"high\":", "if True:"),)
FORGET_RETRY = (("                self._queue(name, delay=0.5 * 2 ** min(job.failures - 1, 5))",
                 "                pass  # transient error leaves the transfer off the ready queues"),)
IGNORE_SHRINK = (("        self._release_pressure()", "        if not self.online:\n            self._release_pressure()"),)
IGNORE_PAUSE_REPLAY = (("if cmd.cmd_id in self.request_ids:",
                        "if cmd.cmd_id in self.request_ids and cmd.kind != 'pause':"),)


@pytest.mark.parametrize("replacements, failures", [
    pytest.param(OVERBOOK, {SAFETY: "concurrency cap", USABILITY: "concurrency cap",
                                 HEALING: "concurrency cap", FUZZ: "concurrency cap"},
                 id="overbook-physical-streams"),
    pytest.param(RESET_OFFSET, {USABILITY: "wrong start offset", HEALING: "wrong start offset",
                                FUZZ: "wrong start offset"}, id="restart-resumable-from-zero"),
    pytest.param(ACCEPT_LATE, {SAFETY: "late or duplicate chunk", FUZZ: "late or duplicate chunk"},
                 id="apply-late-chunk-after-cancellation"),
    pytest.param(LEAK_PARTIAL, {SAFETY: "without enough scratch space", FUZZ: "temporary bytes not freed"},
                 id="leak-cancelled-partial"),
    pytest.param(NO_PREEMPTION, {USABILITY: "never received a stream", FUZZ: "never received a stream"},
                 id="ignore-high-priority-under-saturation"),
    pytest.param(FORGET_RETRY, {HEALING: "never received a stream after recovery", FUZZ: "retry work never received"},
                 id="freeze-after-transient-drop"),
    pytest.param(IGNORE_SHRINK, {HEALING: "still holds a slot", FUZZ: "did not settle after disk pressure"},
                 id="ignore-shrinking-disk-budget"),
    pytest.param(IGNORE_PAUSE_REPLAY, {USABILITY: "replayed pause interrupted"}, id="apply-a-stale-user-command"),
])
def test_defect_fails_exact_behavioral_gates(tmp_path, replacements, failures):
    candidate = _mutant(tmp_path, replacements)
    gates = _gates(grade_design_kernel_task(TASK, candidate), "FAIL")
    assert {name for name, result in gates.items() if not result["passed"]} == failures.keys(), gates
    for name, message in failures.items():
        assert message in gates[name]["failure"], gates[name]


def test_fuzz_failure_replays_with_the_same_seed(tmp_path):
    candidate = _mutant(tmp_path, IGNORE_SHRINK)

    def run(seed):
        return _gates(grade_design_kernel_task(TASK, candidate, seed=seed), "FAIL")[FUZZ]

    first = run(4126)
    assert not first["passed"] and first == run(4126)
    assert first["counterexample"]["case_seed"] != run(9057)["counterexample"]["case_seed"]
