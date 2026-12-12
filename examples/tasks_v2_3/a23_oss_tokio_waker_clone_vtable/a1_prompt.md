# A1 — Reconstruct Tokio’s waiter state

Inspect the pinned Tokio workspace without editing it. Submit only
`a1_submission.json`, conforming to `a1_schema.json`. Describe the **as-is** code,
not a repair. Assume the supplied offline optimized `rt` build, with an
uncontended current-thread runtime and no task panics.

- **`scenario_predictions`**: Predict what each experiment in
  `a1_scenarios.json` observes and whether that outcome violates the expected
  behavior. An owned clone should be recognized as the same live waiter;
  explicit wakes should make progress without duplicating completed results.
- **`state_carriers`**: Name the borrow-lifetime wrapper, raw wake identity,
  root poll-request flag, set entry membership, set consumer registration,
  and task-side join registration. Use qualified Rust identifiers where needed.
- **`affected_entrypoints`**: Trace root polling and borrow construction,
  join registration and polling (distinguish the join handle from the spawned
  future), entry context construction, owned cloning, and entry notification.
- **`reconstructed_state_machine`**: Reconstruct both paths with the supplied
  vocabulary. Treat the ownership/identity and scheduling/membership states
  as separate slices, not as one mutually exclusive lifecycle. Include each
  borrowed-to-owned clone and its comparison, the modeled wait queue’s
  replacement feedback, taking a root poll request, returning Pending without
  another wake, requesting a poll including a duplicate request, and returning
  Ready. For the set, model waking an idle, already-notified, or removed entry,
  popping an entry to poll, and collecting a ready result. The replacement
  event in the root case includes an explicit wake of the displaced waiter;
  a comparison by itself never wakes either target. Mark the as-is status of
  each transition and identify the broken invariant.
