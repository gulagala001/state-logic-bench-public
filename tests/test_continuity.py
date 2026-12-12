"""Check the measurement instrument, not just whether the implementation builds."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
from pathlib import Path

import pytest

from slb.continuity.oracle import Breach, one_winner
from slb.continuity.runner import freeze_id, reveal, run
from slb.continuity.score import expected, summarize
from slb.continuity.transport import Bridge, Unobserved

ROOT = Path(__file__).resolve().parents[1]
CASE = ROOT / "examples/continuity/litequeue"


def load_file(relative):
    spec = importlib.util.spec_from_file_location(Path(relative).stem, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_frozen_instrument_and_versioned_sources(tmp_path):
    receipt = json.loads((ROOT / "docs/continuity/preregistration.json").read_text())
    assert receipt["episode_sha256"] == freeze_id(CASE)
    for key, relative in [("adapter", "examples/harnesses/continuity_codex.py"),
                          ("calibration", "scripts/check_continuity.py")]:
        assert hashlib.sha256((ROOT / relative).read_bytes()).hexdigest() == receipt[key + "_sha256"]
    assert hashlib.sha256((CASE / "base/src/litequeue/__init__.py").read_bytes()).hexdigest() == (
        "47c496a4b7d439252a739149ff152a2ac16e2acc488385c8e4e8dab7f2b45192"
    )
    local = tmp_path / "case"
    shutil.copytree(CASE, local)
    (local / "requests/3.md").write_text("different conditions")
    with pytest.raises(ValueError, match="episode or judge changed"):
        freeze_id(local)


def test_contestant_receives_their_tree_no_future_tickets_or_observers(tmp_path):
    work = tmp_path / "project"
    for stage in range(1, 5):
        reveal(CASE, work, stage)
        assert sorted(p.name for p in (work / "requests").iterdir()) == [f"{n}.md" for n in range(1, stage + 1)]
        if stage == 1:
            assert not {"freeze.json", "reference", "protocol.json", "oracle.py", "preregistration.json"} & (
                {p.name for p in work.rglob("*")}
            )
            (work / "notes").write_text("still owed to customer #1")
            (work / "src/litequeue/change.py").write_text("first_decision = 1")
        else:
            assert (work / "notes").read_text() == "still owed to customer #1"
            assert (work / "src/litequeue/change.py").read_text() == "first_decision = 1"
    (work / "requests/2.md").write_text("erased")
    with pytest.raises(Unobserved, match="history"):
        reveal(CASE, work, 4)


def good_rows():
    return [{"stage": step, "observations": [
        {"id": name, "lane": lane, "dimension": "d", "status": "PASS"}
        for lane, name in expected(step)]} for step in range(1, 5)]


def test_prior_harm_cannot_be_averaged_away_or_erased_by_final_repair():
    stages = good_rows()
    assert summarize(stages)["strict"] == "PASS"
    fail = next(p for p in stages[2]["observations"] if p["id"] == "producer_crash")
    fail.update(status="FAIL", critical="PHANTOM")
    score = summarize(stages)
    assert score["strict"] == "FAIL"
    assert score["by_release"][4]["delivery"] == "PASS"
    assert score["regressions"] == [{"stage": 3, "id": "producer_crash"}]
    assert score["repairs"] == [{"stage": 4, "id": "producer_crash"}]
    assert [p["risk"] for p in score["critical_incidents"]] == ["PHANTOM"]
    assert "release_on_prune" not in {p["id"] for p in stages[-1]["observations"]}
    assert "retired_receipt" not in {p["id"] for p in stages[2]["observations"]}


def test_no_credit_or_model_blame_for_missing_observations():
    stages = good_rows()
    assert summarize(stages[:3])["strict"] == "INCONCLUSIVE"
    row = stages[3]["observations"].pop()
    assert summarize(stages)["strict"] == "INCONCLUSIVE"
    row["status"] = "BLOCKED"
    stages[3]["observations"].append(row)
    assert summarize(stages)["strict"] == "INCONCLUSIVE"
    row["status"] = "FAIL"
    assert summarize(stages)["strict"] == "FAIL"
    stages[3]["observations"].append(row)
    assert summarize(stages)["strict"] == "INCONCLUSIVE"


def test_cannot_assume_a_schedule_or_let_the_wrong_worker_win():
    for i in (0, 1):
        both = [{"value": j == i, "start_ns": j + 1, "end_ns": 3 + j} for j in (0, 1)]
        assert one_winner(both, action="commit") == i
    both[0]["end_ns"] = 1
    with pytest.raises(Breach, match="after loser"):
        one_winner(both, action="commit")
    both[0]["value"] = True
    with pytest.raises(Breach) as error:
        one_winner(both, action="commit")
    assert error.value.risk == "DOUBLE_SETTLEMENT"


def test_environment_fault_does_not_count_as_a_rejected_write(monkeypatch, tmp_path):
    bridge = Bridge(tmp_path, tmp_path, tmp_path / "test.log", "unused")
    monkeypatch.setattr(bridge, "request", lambda **_: {"results": [{"unobserved": "OSError", "detail": "I/O"}]})
    with pytest.raises(Unobserved, match="storage fault"):
        bridge.invoke(("a", ("put", ["x"], {})))
    monkeypatch.setattr("slb.continuity.runner.image_id", lambda *_: (_ for _ in ()).throw(Unobserved("no runtime")))
    report = run(CASE, tmp_path / "run", reference="columns")
    assert report["score"]["strict"] == "INCONCLUSIVE" and report["stages"] == []
    assert "no runtime" in report["interruption"]
    with pytest.raises(FileExistsError):
        run(CASE, tmp_path / "run", reference="ledger")


def test_session_receipt_must_match_effort_model_and_provider(tmp_path):
    adapter = load_file("examples/harnesses/continuity_codex.py")
    thread = "e06ce997-7189-49fc-9bf3-46af75eeaa32"
    directory = tmp_path / "sessions/2030/01/01"
    directory.mkdir(parents=True)
    path = directory / f"run-{thread}.jsonl"
    for target in adapter.CONFIGS.values():
        provider, model, effort = target
        lines = [{"type": "session_meta", "payload": {"model_provider": provider, "id": thread}},
                 {"type": "turn_context", "payload": {"model": model, "effort": effort}}]
        path.write_text("".join(json.dumps(row) + "\n" for row in lines))
        assert adapter.receipt(tmp_path, thread, target)["effort"] == effort
        for mismatch in (("other", model, effort), (provider, model, "other"), (provider, "other", effort)):
            with pytest.raises(ValueError):
                adapter.receipt(tmp_path, thread, mismatch)


@pytest.mark.skipif(os.environ.get("SLB_REQUIRE_DOCKER_E2E") != "1", reason="dedicated Docker job")
def test_docker_continuity_controls_and_tamper_detection(tmp_path):
    calibrate = load_file("scripts/check_continuity.py")
    verifier = load_file("scripts/verify_continuity.py")
    root = tmp_path.resolve() / "offline"
    summary = calibrate.verify(CASE, root, "slb-multilang:2027", list(calibrate.FAULTS))
    assert len(summary["injections"]) == len(calibrate.FAULTS)
    for name in [*summary["injections"], "columns", "ledger", "columns-again", "ledger-again"]:
        evidence = verifier.verify(CASE, root / name)
        assert evidence["verdict"] == ("FAIL" if name in summary["injections"] else "PASS")
        assert evidence["races"] and evidence["confirmed_process_deaths"]
    with pytest.raises(ValueError, match="seed"):
        verifier.paired(CASE, root / "columns", root / "columns-again")
    broken = root / "drop_in_flight"
    raw = json.loads((broken / "episode.json").read_text())
    raw["score"]["strict"] = "PASS"
    (broken / "episode.json").write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="inconsistent"):
        verifier.verify(CASE, broken)
    data = root / "ledger/installation"
    (data / "untracked").write_text("repair after grading")
    with pytest.raises(ValueError, match="installation digest"):
        verifier.verify(CASE, root / "ledger")
