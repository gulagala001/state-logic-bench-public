# A1 — What survives a slot migration?

An application using the async Redis cluster client reports that after a slot
migration finishes, requests on some existing connections still wait much
longer than their configured timeout. In another deployment, `XREAD` can
fail after a node is retired even though ordinary key reads succeed.

Diagnose these symptoms by tracing the pinned source in `workspace/`; do not
change it. For each schedule in `a1_scenarios.json`, including the counterfactuals
and boundaries not covered by the incident, predict what this version **actually**
does and whether that observation violates the contract.

Submit `a1_submission.json` following `a1_schema.json`: include every
`scenario_predictions` entry and a `repro_test` with its path and complete source.
Write one minimal offline pytest test at
`tests/test_slb_a1_repro.py::test_slb_repro_smigrated_reset`. Exercise one of the
symptoms and assert the healthy behavior: the test must fail on the supplied
code and pass after repair. Use in-process peers if needed; do not inspect source
text, repository metadata, or filesystem differences to decide the result.
