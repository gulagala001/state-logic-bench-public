# A1 — Reconstruct the AsyncIOScheduler wakeup lifecycle

Inspect the pinned APScheduler source in `workspace/`. Do not change it. Use
`a1_schema.json` to write `a1_submission.json` with all four fields:

- `scenario_predictions`: For each scenario in `a1_scenarios.json`, give the
  `observed_outcome` token for the pinned code and whether that observation
  `violates_contract`. The contract here is that a transient processing failure
  must not leave a running scheduler indefinitely unable to process scheduled
  jobs without user intervention. An empty or deliberately paused scheduler
  may wait indefinitely. A job submitted before a problem is not evidence of
  recovery.
- `state_carriers`: Give source identifiers for the field carrying the public
  scheduler lifecycle and the field holding the delayed asyncio callback.
- `affected_entrypoints`: Give source identifiers for the callback that services
  wakeups, the shared job-processing method, and the two methods that install
  and cancel the delayed callback. Use qualified identifiers where needed.
- `reconstructed_state_machine`: Model one scheduler's wakeup lifecycle using
  the supplied vocabulary. `PROCESSING` starts when the queued callback is
  serviced; collapse the event-loop enqueue hop into edges to that state.
  Distinguish normal idle (no next work) from loss of autonomous progress (still
  running after an error), even though neither has a delayed callback. Separate
  pausing with a delayed callback still outstanding from being paused with none.
  Model a callback serviced while paused by its effect on the paused state,
  without counting it as an active job-processing pass. Include both start
  modes, a timer-driven pass, healthy completion with and without a next run,
  the two failure paths, adding a job from both forms of quiescence, and pause,
  resume (after the outstanding callback has been serviced) and shutdown.
  Omit no-op self-loops.
  Mark edges `present_healthy`, `present_buggy`, or `missing_recovery`.
  For a missing edge give the intended source, event, and destination. Select
  the `broken_invariant` from the supplied vocabulary.

Submit the JSON diagnosis only; this part does not ask for a repair.
