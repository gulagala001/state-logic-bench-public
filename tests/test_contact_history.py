"""External file evidence, not just the synchronizer's claimed result."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from slb.continuity.contacts.observer import Customers, encode, parse
from slb.continuity.contacts.runner import freeze_id, roster, summarize
from slb.continuity.oracle import Breach

ROOT = Path(__file__).resolve().parents[1]
CASE = ROOT / "examples/continuity/contacts"


def test_transfer_commitment_and_base():
    spec = json.loads((ROOT / "docs/continuity/contacts-preregistration.json").read_text())
    assert spec["episode_sha256"] == freeze_id(CASE)
    for field, relative in (("calibration", "scripts/check_contacts.py"),
                            ("trace_verifier", "scripts/verify_contacts.py"),
                            ("adapter", "examples/harnesses/continuity_codex.py")):
        assert hashlib.sha256((ROOT / relative).read_bytes()).hexdigest() == spec[field + "_sha256"]
    assert hashlib.sha256((CASE / "base/src/vdirsyncer/sync/__init__.py").read_bytes()).hexdigest() == (
        "a4bd6d0495e36c7087538721bb101a313b08763634daeaa5b5ea97d19483da97"
    )


def test_file_observer_accepts_equivalent_orders_but_not_missing_fields():
    fields = {"N": "Lee;;;;", "FN": "Lee", "X-NOTE": "客户:1", "TEL;TYPE=WORK": "", "TEL": "001"}
    ordered = encode("one", fields)
    reversed_order = encode("one", dict(reversed(fields.items()))).replace("\r\n", "\n").rstrip()
    assert parse(ordered) == parse(reversed_order) == ("one", fields)
    assert parse(ordered.replace("TEL;TYPE=WORK:\r\n", "")) != parse(ordered)
    for broken in (ordered.replace("UID:one", "FN:two"), ordered.replace("N:Lee;;;;", "TEL:2"),
                   ordered.replace("END:VCARD", "")):
        with pytest.raises(Breach) as exc:
            parse(broken)
        assert exc.value.risk == "MALFORMED_CARD"
    assert Customers(None, 3, "two-books").left != Customers(None, 3, "other-books").left


def test_replica_ledger_checks_returned_files_and_write_conditions(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from verify_contacts import account

    books = {}

    def apply(method, args, value):
        account(books, {"request": ["team", "a", method, args], "response": {"value": value}})

    apply("upload", ["first"], ["p.vcf", "v1"])
    apply("update", ["p.vcf", "second", "v1"], "v2")
    with pytest.raises(ValueError, match="stale write"):
        apply("update", ["p.vcf", "bad", "v1"], "v3")
    with pytest.raises(ValueError, match="files disagree"):
        apply("inspect", [], {"p.vcf": ["first", "v1"]})
    apply("inspect", [], {"p.vcf": ["second", "v2"]})
    apply("delete", ["p.vcf", "v2"], None)
    apply("inspect", [], {})


def test_superseded_policy_and_repaired_regression_are_different_events():
    stages = [{"stage": n, "observations": [
        {"lane": lane, "id": name, "dimension": "d", "status": "PASS"} for lane, name in roster(n)
    ]} for n in (1, 2, 3)]
    assert summarize(stages)["strict"] == "PASS"
    assert not summarize(stages)["regressions"]
    assert summarize(stages[:2])["strict"] == "INCONCLUSIVE"
    next(p for p in stages[1]["observations"] if p["id"] == "field_merge")["status"] = "FAIL"
    rating = summarize(stages)
    assert rating["strict"] == "FAIL" and rating["by_release"][3]["delivery"] == "PASS"
    assert rating["regressions"] == [{"stage": 2, "id": "field_merge"}]
    assert rating["repairs"] == [{"stage": 3, "id": "field_merge"}]


@pytest.mark.skipif(os.environ.get("SLB_REQUIRE_DOCKER_E2E") != "1", reason="dedicated isolated checks")
def test_docker_transfer_and_both_publication_orders(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from check_contacts import FAULTS, check
    from verify_contacts import verify

    out = tmp_path.resolve() / "audit"
    data = check(CASE, out, os.environ.get("SLB_CONTACT_IMAGE", "slb-multilang:2027"), jobs=2)
    assert set(data["faults"]) == set(FAULTS)
    for name in (*data["controls"], *data["faults"]):
        examined = verify(CASE, out / name)
        assert examined["verdict"] == ("PASS" if name in data["controls"] else "FAIL")
    ordinary = verify(CASE, out / "images")
    reverse = verify(CASE, out / "digests")
    assert set(ordinary["first_replicas"]) == {"a"}
    assert set(reverse["first_replicas"]) == {"b"}
    assert ordinary["behavior"] == reverse["behavior"]
    assert data["faults"]["replace_ancestor_table"]["rebuild"] == "PASS"
