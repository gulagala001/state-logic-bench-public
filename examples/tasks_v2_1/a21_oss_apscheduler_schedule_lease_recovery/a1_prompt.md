# A1 — Reconstruct APScheduler's schedule lifecycle

Inspect the pinned APScheduler source in `workspace/`. Do not change it. The
scenarios in `a1_scenarios.json` describe observations from the code as it runs,
not just promises in the API documentation. Use `a1_schema.json` to write
`a1_submission.json` with all four fields:

- `scenario_predictions`: Give one `observed_outcome` token per scenario and
  say whether that as-is observation violates the expected behavior in
  `violates_contract`. Trace the stated backend and distinguish a job from
  the schedule that produces it.
- `state_carriers`: Name the concrete runtime fields that carry a schedule's
  lease state, using source identifiers rather than descriptions.
- `affected_entrypoints`: Name the concrete entrypoints involved in datastore
  housekeeping and in deciding when scheduling resumes. Cover the in-memory
  and SQL implementations as well as the datastore interface or the document
  store implementation. Use qualified source identifiers to disambiguate them.
- `reconstructed_state_machine`: Use the supplied vocabulary to list the
  states and transition tuples for a `schedule`. Treat the states as lifecycle
  abstractions, not an enum you should expect to find in the source. For each
  edge, mark it `present_healthy`, `present_buggy`, or `missing_recovery`.
  Include ordinary acquisition and release, the effect of an owner crash
  before lease expiry, expiry itself, pausing and resuming, both finished
  schedule cases, and the faulty or missing path you infer. For a missing
  edge, give its intended source, event, and destination rather than marking
  it healthy. Select the `broken_invariant` from the supplied vocabulary.

Submit the JSON diagnosis only; this part does not ask for a repair.
