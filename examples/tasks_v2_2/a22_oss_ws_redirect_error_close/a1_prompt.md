# A1 — Reconstruct the WebSocket client handshake lifecycle

Read the pinned `ws` source in `workspace/` without changing it. Submit
`a1_submission.json` using `a1_schema.json`. Predict what **this checkout**
does, not what a repaired version ought to do.

- **`scenario_predictions`**: Select the observation for each case in
  `a1_scenarios.json` and mark whether it violates the public contract. If
  the constructor cannot start the very first request because of incompatible
  options, a synchronous throw is expected. Once it returns a client, a
  failed opening handshake in these cases should produce `error` followed
  by `close`, without `open` or an uncaught exception. `readyState` should be
  `CLOSED` at `close`. The probes register event listeners immediately after
  construction; they can observe a process-level uncaught exception without
  letting Node exit. That listener does not repair or close the client.
- **`state_carriers`**: Give the backing identifiers for the current lifecycle
  state, the redirect count, and the pending HTTP request.
- **`affected_entrypoints`**: Identify the client setup routine reached by
  the constructor, the helper that aborts an HTTP handshake, the routine
  that notifies the client of an error and closes it, and the method that
  completes the client's close event. For both identifier lists, use source
  identifiers, either simple or dot-qualified (e.g. `Owner.member`).
- **`reconstructed_state_machine`**: Model one client attempt. Distinguish
  initial request setup from redirected request setup; successful creation
  of either kind leads to waiting for a handshake response. Redirect setup
  includes resolving and validating the target. `constructor_threw` means
  the caller never received an instance. `escaped_exception` means the
  asynchronous attempt threw out to Node without a lifecycle transition;
  it is not a value of `readyState`. Use `closing` for both an orderly
  shutdown and handshake failure once closure begins. `finalize_close`
  covers the transition that publishes the final close event.

  Include first-request creation, redirect following and request creation,
  an exception from request creation in each setup context, rejection of an
  invalid redirect target, refusal of a redirect with following disabled,
  exhaustion of the redirect limit, upgrade success, and normal close.
  Mark actual edges `present_healthy` or `present_buggy`. Use
  `missing_recovery` for the required but absent recovery edge, if any,
  and choose the broken invariant. The candidate vocabulary specifies
  names, not the edges or their status.

Submit the JSON diagnosis only, not a patch.
