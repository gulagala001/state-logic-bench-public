# A1 — Reconstruct the outbound connection lifecycle

Inspect the pinned Tornado source in `workspace/` without changing it. Write
`a1_submission.json` following `a1_schema.json`. Report what the pinned code
actually does, not what a proposed repair would do.

- `scenario_predictions`: For each case in `a1_scenarios.json`, choose the
  observed outcome token and independently say whether it violates the contract.
  A call that exits without returning a stream must not leave an unowned stream
  open. A successful call should return a usable stream.
- `state_carriers`: Name concrete source identifiers for the aggregate TCP
  result, the collection tracking in-flight candidate streams, and the TLS
  handshake result. Include the owning class or function when useful.
- `affected_entrypoints`: Use source identifiers for the public connection
  operation, the candidate-completion handler, the pending-cancellation cleanup
  in the address race, and the operation that initiates the TLS handoff.
- `reconstructed_state_machine`: Model one `tcp_connect_attempt` as a whole
  outbound call, not as one address or the lifetime of a returned stream.
  Use the supplied state, event, and invariant vocabulary. A `*_ready` state
  means success has been published for that phase, not that the stream has
  reached the caller. Use `cancelled_closed` also when cancellation happens
  before any socket is opened. List these transition categories:

  1. Start the call; resolution succeeds or fails.
  2. While TCP is pending, retry the next address after a failed candidate or
     start the alternate family when its stagger timer fires. Include these two
     self-loops because the active attempts change even though the call stays
     pending. Distinguish a winning TCP connection from exhaustion of all
     candidates.
  3. With a TCP connection ready, return a plaintext stream or begin TLS. Include
     both handshake success and failure, and the successful return of a TLS
     stream after the handshake.
  4. Caller cancellation in each of the three pending phases (resolution, TCP,
     TLS), and deadline expiry in each of those phases.
  5. Caller cancellation after TCP success or TLS success, but before the call
     consumes that phase's result. Model the observed end state for each.

  For each edge use `present_healthy` or `present_buggy` for actual behavior;
  `missing_recovery` can describe an absent edge, not replace the observed path.
  Select the `broken_invariant` that best explains the incorrect behavior.
  No other self-loops are required.

Submit the JSON diagnosis only; do not submit a code patch for A1.
