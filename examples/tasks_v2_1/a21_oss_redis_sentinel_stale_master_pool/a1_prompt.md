# A1 — Reconstruct async Sentinel master pool routing

Inspect the pinned redis-py source in `workspace/` without changing it. Use
`a1_schema.json` to write `a1_submission.json` with all four fields:

- `scenario_predictions`: For each scenario, choose the `observed_outcome`
  for the **pinned** implementation. `NEXT_AT_X` describes a command on the
  next checkout; `PAIR_AT_X_Y` lists the destinations in checkout order;
  `SAME_A_SESSION` requires the same TCP session, not just the same address;
  `FRESH_AT_B` describes a command from a separate, fresh pool. Set
  `violates_contract` using this contract: once this pool learns the new
  master, later checkouts must route to the latest master it learned. A
  change in Sentinel's answer alone does not imply that an existing pool
  has learned it. A command already using an old socket need not be interrupted
  on discovery. All endpoints stay reachable and keep serving commands.
- `state_carriers`: Name the source fields for the pool's last discovered
  master, its available and checked-out connection collections, the socket
  reader used as the connected fast-path guard, and the host and port of the
  connection (two identifiers).
- `affected_entrypoints`: Name the pool methods for resolving the master,
  checking out a ready-to-use connection, and returning a connection, plus
  the managed connection's connect path. Either the managed connection's
  connect entrypoint or its retry body is acceptable. Class-qualified or
  file-qualified identifiers are fine.
- `reconstructed_state_machine`: Use the supplied vocabulary for **one
  connection** in one master pool. `CURRENT` and `OLD` refer to its live TCP
  endpoint relative to the last address learned by **this pool**. `OFFLINE`
  means there is no live socket (including a new connection), regardless of
  retained host/port fields. A checkout event covers the point where the
  connection is ready to send a command. Consider the following events in
  otherwise quiescent execution:
  1. Checkout without a live socket (`checkout_without_socket`); return a
     current connection (`return_current`); checkout a live idle connection
     (`checkout_live_idle`) both when it is current and when it is old.
  2. Discovery changes the known address away from a current connection's
     endpoint (`learn_different_master`). Model its effects on both idle
     and checked-out connections. Also model discovery changing the known
     address back to the endpoint of a still-borrowed old connection
     (`learn_held_endpoint_is_master`).
  3. Return an old connection after this pool learned a different address
     (`return_old`). Record the pinned behavior and, separately, any
     missing recovery on that return. Use the intended destination for a
     missing edge.

  List the states and mark each modeled transition `present_healthy`,
  `present_buggy`, or `missing_recovery`. Select `broken_invariant` from the
  supplied vocabulary. Do not add no-op edges for unchanged discovery or
  for a change in Sentinel's answer that the pool has not yet observed.

Submit the JSON diagnosis only; this part does not ask for a repair.
