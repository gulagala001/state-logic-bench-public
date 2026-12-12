# A1 — Reconstruct replicated pull reply behavior

Read the pinned NATS Server source under `workspace/` without modifying it.
Submit only `a1_submission.json` conforming to `a1_schema.json`. Diagnose
this checkout; do not write a patch or predict a future implementation.

- **`scenario_predictions`**: For each scenario, predict the statuses seen
  on the wire and whether the observation violates the pull contract. The
  scenarios use a three-replica stream and consumer with explicit acks, no
  redelivery, and a network delay short enough that leadership stays put.
  Data must precede statuses deferred behind it, and every deferred status
  must be sent once in the order it was generated. Use the supplied tokens:
  `COMPLETE` means 409 Batch Completed; `BYTE_LIMIT` means 409 Message Size
  Exceeds MaxBytes; `TIMEOUT_1` means 408 Request Timeout with one pending
  message; `NO_MESSAGES` means 404 No Messages; `NONE` means no status.
  `_THEN_` orders replies or observation rounds on one inbox; `_AND_`
  separates observations on distinct inboxes.
- **`state_carriers`**: Name the delivery buffer used before replication
  applies, per-reply tracking, the last delivery sequence and status slots
  in that tracking, and the outgoing queue. Use Go identifiers (qualified
  by declaring type where ambiguous).
- **`affected_entrypoints`**: Identify the delivery path that selects
  immediate vs. replicated delivery, the method that records a replicated
  delivery, the common status dispatch, the waiting-request timeout and
  byte-limit handlers, the replicated delivery apply handler, and the
  helper that clears outstanding delivery state on step-down.
- **`reconstructed_state_machine`**: Model one reply subject for one
  consumer. `IDLE` has no pending replicated delivery. The pending states
  distinguish zero statuses, one status, and two or more generated statuses
  where some have already been lost (`PENDING_LOST_STATUS`) or all have been
  retained (`PENDING_ALL_STATUSES`). A loss is a history distinction even
  if it has no separate representation in memory. List the states that
  actually occur on base; use the vocabulary for missing destinations too.
  `issue_status` covers the common dispatch after a status has been generated,
  not independent request validation. `apply_earlier_delivery` applies a
  delivery for this reply before its latest queued sequence; `apply_last_delivery`
  matches that latest sequence. `reset_leader_work` is abandonment of the
  old leader's local work, not a replication commit.

For the reachable states, include starting or extending a pending delivery,
status generation (including a second and further status), earlier and last
apply, and clearing pending state on step-down. Label present behavior
`present_healthy` or `present_buggy`; a last apply that releases an incomplete
set is buggy. Include the missing loss-free transition when a second status
is generated. Select the `broken_invariant` from the supplied vocabulary.
