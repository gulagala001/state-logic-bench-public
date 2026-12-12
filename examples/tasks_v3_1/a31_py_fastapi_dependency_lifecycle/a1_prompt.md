# A1 — Resources still checked out after client work stops

FastAPI applications see resources left checked out after a server cancels an
ASGI call. They use async generator dependencies, including ones whose release
does another async operation. Some handlers never even ran.

Inspect the pinned code in `workspace/` without editing it. Predict each
schedule in `a1_scenarios.json` on this version, not a repaired version. All
calls run directly under AnyIO on asyncio; cancellation is by an enclosing
AnyIO cancel scope unless stated otherwise. Each dependency acquires at yield.
Release is recorded only after its cleanup work completes. By the time the
ASGI call unwinds, every acquired resource should have been released exactly
once, even after cancellation. Unacquired resources need no release.

For a single dependency report NOT_ACQUIRED, RELEASED or UNRELEASED. For two,
report BOTH_RELEASED, FUNCTION_ONLY, REQUEST_ONLY or NEITHER_RELEASED according
to which releases finished. Mark whether this violates the contract.

Submit `a1_submission.json` matching `a1_schema.json`. Alongside your predictions,
supply a minimal, offline pytest test at
`tests/test_slb_a1_repro.py::test_dependency_lifetime`. Exercise a reported
symptom through the app, asserting healthy behavior: fail on this version and
pass on the repaired version. Do not infer the version from files or metadata.
