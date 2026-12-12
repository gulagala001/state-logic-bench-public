# A1 — Reconstruct the lifecycle of a memory object stream operation

Inspect the pinned AnyIO source in `workspace/` without changing it. Use
`a1_schema.json` to write `a1_submission.json` with all four fields:

- `scenario_predictions`: For each scenario, choose the `observed_outcome`
  token for the **pinned implementation** on asyncio, and set
  `violates_contract` according to whether that outcome is consistent with the
  stream's expected behavior. Do not predict what a repaired version would do.
- `state_carriers`: Give concrete source identifiers for the handle's closed
  status and its reference to shared channel state, the live handle count on
  each end, the records of waiting sends and receives, the item buffer, and
  the field that carries an item handed directly to a waiting receiver.
- `affected_entrypoints`: Name the blocking and nonblocking send and receive
  entrypoints and the close and clone entrypoints on both ends. Use qualified
  identifiers when the same method name appears on both ends.
- `reconstructed_state_machine`: Use the supplied `memory_object_stream`
  vocabulary to follow one focal send or receive, not an entire task group.
  Model the result of a closure after letting runnable tasks settle, unless
  the transfer has already been committed and the task has yet to resume.
  Cover these cases:
  1. A send or receive starts and has to wait, and the peer later makes the
     handoff that commits that transfer.
  2. The operation's own handle closes while it is waiting. Show what the
     pinned code does, any missing resolution, and what a later matching
     peer operation can do to the original call.
  3. The last handle on the opposite end closes while the call is waiting.
     Also model the close of a non-final peer handle: if the operation is
     still waiting, record that explicitly as a self-loop.
  4. The operation's own handle closes between a committed handoff and the
     task's resumption. If the transfer remains committed, record that as a
     self-loop; model resumption as a separate edge.
  5. A new operation is attempted on an already closed handle.

  Include the states used by these edges. Mark each edge `present_healthy`,
  `present_buggy`, or `missing_recovery`. For a missing edge, use its intended
  destination. Select `broken_invariant` from the supplied vocabulary.

Submit the JSON diagnosis only; this part does not ask for a repair.
