"""Exercise the exporter and grader with standalone, black-box submissions."""

import ast
import json
import re
from pathlib import Path

import pytest

from slb.design_kernels import get_design_kernel
from slb.v2.track_b_kernel import export_design_kernel_task, grade_design_kernel_task


TASK_ID = "b21_edge_cache_revalidation_engine"
TASK = Path(__file__).resolve().parents[1] / "examples" / "tasks_v2_1" / TASK_ID
FENCED = TASK / "references/reference_fenced_singleflight.py"
JOURNAL = TASK / "references/reference_journal_reconciler.py"
SAFETY, USABILITY, HEALING, FUZZ = GATES = (
    "gate1_safety", "gate2_usability", "gate3_self_healing", "gate4_fuzz_interleaving",
)


def _gates(report, verdict):
    assert report["verdict"] == verdict, report
    assert report["official_eligible"] is False
    assert (report["score"], report["termination_reason"]) == {
        "PASS": (1, "COMPLETED"), "FAIL": (0, "COUNTEREXAMPLE_FOUND"),
    }[verdict]
    assert (report["task_id"], report["track"], report["tier"], report["quadrant"], report["origin_date"],
            report["family"]) == (TASK_ID, "B", 3, "distributed_physical_control", "2026-11-26",
                                  "edge_cache_revalidation_engine")
    gates = report["stats"]["gates"]
    assert set(gates) == set(GATES)
    assert report["coverage"] == [f"SAMPLED({gates[FUZZ]['checks_run']})"]
    for result in gates.values():
        assert result["checks_run"] > 0
        if result["passed"]:
            assert result["failure"] is None and result["counterexample"] is None
        else:
            assert result["failure"]
            assert result["counterexample"]["scenario"] and result["counterexample"]["trace"]
    return gates


@pytest.mark.parametrize("reference", [FENCED, JOURNAL], ids=["fenced-singleflight", "journal-reconciler"])
def test_both_reference_architectures_pass_all_four_gates(reference):
    report = grade_design_kernel_task(TASK, reference)
    gates = _gates(report, "PASS")
    assert all(result["passed"] for result in gates.values())
    assert gates[FUZZ]["checks_run"] == 20
    assert report["stats"]["verification"] == "DESIGN_4GATE_VERIFIED"


def test_registered_as_the_requested_kernel():
    name = json.loads((TASK / "task.json").read_text(encoding="utf-8"))["design_kernel_spec"]
    assert name == get_design_kernel(name).name == "edge_cache_revalidation_engine"


def test_export_is_starter_only_and_leak_free(tmp_path):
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
    for path in dest.iterdir():
        assert not re.search(r"reference_(?:fenced_singleflight|journal_reconciler)|gate[1-4]_|"
                             r"private_anchor|design_kernel_spec|case_seed|doeixd/pocket|varnishcache",
                             path.read_text(encoding="utf-8"))
    with pytest.raises(FileExistsError):
        export_design_kernel_task(TASK, tmp_path)


def test_prompt_leaves_internal_mechanism_open():
    prompt = (TASK / "prompt.md").read_text(encoding="utf-8").lower()
    assert len(prompt.split()) < 300
    assert not re.search(r"^\s*\|.*\|\s*$|```|transition (?:matrix|table)", prompt, re.M)
    assert not re.search(r"gate[1-4]_|reference_\w+|verifier|case_seed|\d+[- ]seeds?|"
                         r"\b(?:generation|epoch|singleflight|state enum|event journal)\b|"
                         r"\b\d+(?:\.\d+)?\s*(?:ms|seconds?|minutes?|attempts)", prompt)
    for concern in ("fresh", "grace", "purge", "origin", "deadline", "unrelated", "retry storm"):
        assert concern in prompt


def test_contract_contains_only_immutable_origin_metadata_and_world_ports():
    tree = ast.parse((TASK / "contract.py").read_text(encoding="utf-8"))
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    assert classes.keys() == {"OriginResponse", "WorldBackend", "EdgeCache"}
    assert not any(isinstance(n, (ast.FunctionDef, ast.Assign, ast.AnnAssign)) for n in tree.body)
    record = classes["OriginResponse"]
    assert [ast.unparse(d) for d in record.decorator_list] == ["dataclass(frozen=True)"]
    assert [n.target.id for n in record.body if isinstance(n, ast.AnnAssign)] == ["body", "fresh_s", "grace_s"]
    assert not any(isinstance(n, ast.FunctionDef) for n in record.body)
    for name, expected in {
        "WorldBackend": "now origin_timeout_s start_origin_fetch cancel_origin_fetch reply_client",
        "EdgeCache": "__init__ on_client_request on_origin_result on_purge on_clock_tick",
    }.items():
        cls = classes[name]
        assert [ast.unparse(base) for base in cls.bases] == ["Protocol"]
        assert all(isinstance(n, ast.FunctionDef) for n in cls.body)
        assert {n.name for n in cls.body} == set(expected.split())
        for method in cls.body:
            assert all(isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
                       and (isinstance(n.value.value, str) or n.value.value is Ellipsis) for n in method.body)


# Faults are source edits to a working reference, then submitted in the same
# isolated subprocess as any solution. They do not patch the verifier or use
# its ledger. Text anchors keep each injected defect small and auditable.
def _mutant(tmp_path, edits):
    code = FENCED.read_text(encoding="utf-8")
    for before, after in edits:
        assert code.count(before) == 1, before
        code = code.replace(before, after)
    path = tmp_path / "solution.py"
    path.write_text(code, encoding="utf-8")
    return path


PURGE_RACE = (
    ("        if flight.generation != slot.generation or fetch_id != slot.flight:\n            return",
     "        if flight.generation != slot.generation or fetch_id != slot.flight:\n"
     "            if response is not None and slot.flight is None:\n"
     "                slot.body = response.body\n"
     "                slot.fresh_until = slot.serve_until = self.world.now() + response.fresh_s\n"
     "            return"),
)
PURGE_RACE_WITH_REPLACEMENT_IN_FLIGHT = (
    ("        if flight.generation != slot.generation or fetch_id != slot.flight:\n            return",
     "        if flight.generation != slot.generation or fetch_id != slot.flight:\n"
     "            if response is not None and slot.flight is not None:\n"
     "                self._answer(slot, response.body)\n"
     "            return"),
)
HERD = (("if slot.flight is None and now >= slot.retry_at:", "if now >= slot.retry_at:"),)
NO_CLOCK_TIMEOUT = (
    ("        while self.deadlines and self.deadlines[0][0] <= now_s:",
     "        while False:  # assume transport calls us back"),
    ("        self._expire(slot, now)\n", ""),
)
ACCEPT_DEADLINE = (("if response is None or now >= flight.deadline:", "if response is None:"),)
BYPASS_CACHE = (("if slot.body is not None and now < slot.serve_until:", "if False:"),)
REJECT_ALL = (
    ("    def on_client_request(self, request_id: str, key: str) -> None:\n",
     "    def on_client_request(self, request_id: str, key: str) -> None:\n"
     "        self.world.reply_client(request_id, None)\n        return\n"),
)
NEVER_EXPIRE = (("if slot.body is not None and now < slot.serve_until:", "if slot.body is not None:"),)
NO_REVALIDATION = (("                self._start(key, slot, now)\n", "                pass  # stale data is good enough\n"),)
CROSS_KEY = (
    ("        slot = self.keys.setdefault(key, _Key())\n        now = self.world.now()",
     "        slot = self.keys.setdefault(key.split('.')[0], _Key())\n        now = self.world.now()"),
    ("\n        slot = self.keys[flight.key]\n", "\n        slot = self.keys[flight.key.split('.')[0]]\n"),
    ("\n                slot = self.keys[flight.key]\n", "\n                slot = self.keys[flight.key.split('.')[0]]\n"),
    ("    def on_purge(self, key: str) -> None:\n        slot = self.keys.setdefault(key, _Key())",
     "    def on_purge(self, key: str) -> None:\n        slot = self.keys.setdefault(key.split('.')[0], _Key())"),
)
NO_BACKOFF = (("slot.retry_at = now + min(8.0, 0.5 * 2 ** min(slot.misses - 1, 4))", "slot.retry_at = now"),)
OLD_FAILURE_WAKES_NEW_WAITERS = (
    ("        if flight.generation != slot.generation or fetch_id != slot.flight:\n            return",
     "        if flight.generation != slot.generation or fetch_id != slot.flight:\n"
     "            if response is None:\n"
     "                self._answer(slot, None)\n"
     "            return"),
)


INELIGIBLE = "ineligible body"
NO_FETCH = "no origin fetch"
STALLED = "client requests stayed stalled or unsuccessful"
DUPLICATE = "duplicate concurrent origin fetch"
NO_REPLY = "client reply did not arrive"


@pytest.mark.parametrize("edits, failures", [
    pytest.param(PURGE_RACE, {SAFETY: INELIGIBLE, FUZZ: INELIGIBLE},
                 id="late-pre-purge-refresh-overwrites-replacement"),
    pytest.param(PURGE_RACE_WITH_REPLACEMENT_IN_FLIGHT, {SAFETY: INELIGIBLE, USABILITY: INELIGIBLE, FUZZ: INELIGIBLE},
                 id="late-pre-purge-refresh-replies-to-new-waiters"),
    pytest.param(HERD, dict.fromkeys(GATES, DUPLICATE), id="concurrent-cold-miss-herd"),
    pytest.param(NO_CLOCK_TIMEOUT, {HEALING: STALLED, FUZZ: STALLED}, id="waiters-wedge-on-silent-origin"),
    pytest.param(ACCEPT_DEADLINE, {HEALING: INELIGIBLE}, id="accept-completion-at-deadline"),
    pytest.param(BYPASS_CACHE, {USABILITY: NO_REPLY, HEALING: NO_REPLY, FUZZ: NO_REPLY},
                 id="bypass-cache-on-every-read"),
    pytest.param(REJECT_ALL, {USABILITY: NO_FETCH, HEALING: NO_FETCH, FUZZ: NO_FETCH}, id="reject-all-reads"),
    pytest.param(NEVER_EXPIRE, {USABILITY: INELIGIBLE, HEALING: INELIGIBLE, FUZZ: INELIGIBLE},
                 id="serve-expired-body"),
    pytest.param(NO_REVALIDATION, {USABILITY: NO_FETCH, HEALING: NO_FETCH, FUZZ: NO_FETCH},
                 id="serve-stale-without-refreshing"),
    pytest.param(CROSS_KEY, {SAFETY: INELIGIBLE}, id="collapse-distinct-keys-to-the-same-slot"),
    pytest.param(NO_BACKOFF, {HEALING: "origin retry storm"}, id="retry-storm-after-origin-errors"),
    pytest.param(OLD_FAILURE_WAKES_NEW_WAITERS, {FUZZ: "late report must not disturb the newest batch"},
                 id="obsolete-failure-replies-to-new-waiters"),
])
def test_defect_fails_the_relevant_black_box_gates(tmp_path, edits, failures):
    report = grade_design_kernel_task(TASK, _mutant(tmp_path, edits))
    gates = _gates(report, "FAIL")
    assert {name for name, result in gates.items() if not result["passed"]} == failures.keys(), gates
    for name, reason in failures.items():
        assert reason in gates[name]["failure"], gates[name]
    primary_gate = next(name for name in GATES if name in failures)
    assert report["counterexample"] == {**gates[primary_gate]["counterexample"], "gate": primary_gate}


def test_fuzz_counterexample_replays_with_the_same_seed(tmp_path):
    candidate = _mutant(tmp_path, OLD_FAILURE_WAKES_NEW_WAITERS)

    def run(seed):
        return _gates(grade_design_kernel_task(TASK, candidate, seed=seed), "FAIL")[FUZZ]

    first = run(48237)
    assert not first["passed"] and first == run(48237)
    other = run(90284)
    assert not other["passed"]
    assert first["counterexample"]["case_seed"] != other["counterexample"]["case_seed"]
    assert first["counterexample"]["trace"] != other["counterexample"]["trace"]
