# A1 — Reconstruct the Undici Agent’s per-origin pool lifecycle

Inspect the pinned Undici source in `workspace/` without changing it. Submit
`a1_submission.json` following `a1_schema.json`. Predict what this checkout
actually does, not what you would implement to fix it.

- **`scenario_predictions`**: For each case in `a1_scenarios.json`, choose an
  `observed_outcome` and say whether the observed base behavior `violates_contract`.
  For these HTTP/1.1 cases, an open Agent should reclaim a disconnected pool once
  it has no work left, free that origin's capacity, and leave live or genuinely
  queued work alone. Explicit Agent close should finish accepted work and reject
  later requests. Do not treat a connected but idle keep-alive socket as a leak.
  Observe the post-disconnect cases after the transport notification and its
  immediate follow-up work, before fixture teardown. Do not wait for idle expiry.
- **`state_carriers`**: Give concrete source identifiers for the Agent's
  dispatcher registry and distinct-origin accounting, the Pool's aggregate
  pending-work count, and the underlying Client's queue or pending cursor used
  to calculate pending work.
- **`affected_entrypoints`**: Identify the Agent's routing operation, the
  unused-dispatcher cleanup callback, the HTTP/1.1 socket-close handler, the
  operation that resumes the Client queue after socket close, and the explicit
  Agent close operation. Use simple names or dot-qualified identifiers (for
  example `Owner.operation`), without JavaScript indexing punctuation.
- **`reconstructed_state_machine`**: Model one origin's Pool under an Agent
  within the scope of these scenarios. An `unregistered` origin has not yet been
  requested; `POOL_RECLAIMED` tracks removal and close of a prior pool while the
  Agent remains open. `POOL_ACTIVE` covers at least one live connection,
  whether active or idle. In the absence of a connection, distinguish the
  `DISCONNECT_WITH_PENDING` snapshot from the state after queue processing.
  `POOL_LEAKED_AFTER_ABORT` refers only to a disconnected, empty pool that
  remains registered and open.
  The pending snapshot can include an aborted Client entry or real queued work;
  the latter can also make the Pool busy. Use
  `agent_closing` and `agent_closed` for the explicit Agent shutdown path.

  Include creation or replacement and connection establishment, ordinary final
  disconnect after full response completion, last disconnect with a pending
  snapshot and its two continuations (aborted entry discarded or genuine queued
  work reconnected), a disconnect with an active sibling, and a graceful close
  initiated with a connected request still active. Show both the observed broken
  path and any missing recovery needed after that path. Use `present_healthy` or
  `present_buggy` for observed edges, and `missing_recovery` for an edge that
  should exist but does not. Select the invariant that the base behavior breaks.

Submit only the JSON diagnosis; do not submit a code patch for A1.
