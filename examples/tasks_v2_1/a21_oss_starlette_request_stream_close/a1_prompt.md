# A1 — Reconstruct the lifecycle of a request body reader

Inspect the pinned Starlette source in `workspace/` without changing it. Use
`a1_schema.json` to write `a1_submission.json` with all four fields:

- `scenario_predictions`: For each scenario, choose the `observed_outcome` of
  the **pinned implementation** on asyncio and set `violates_contract`. The
  framework should not leave readers it manages suspended after it is done
  with them. Normal body bytes, response or error, and disconnect behavior
  should be preserved. Predict the pinned behavior, not the repaired behavior.
- `state_carriers`: Give concrete source identifiers for the request's ASGI
  receive callable, its record of body consumption, buffered body bytes and
  client disconnect, and the middleware request's separate records of whether
  downstream has seen the end of the body or a disconnect. Qualify identifiers
  by class to disambiguate the two sets of records.
- `affected_entrypoints`: Name the request's stream, body buffering and form
  parsing entrypoints, and the middleware's ASGI entrypoint and the receive
  adapter it uses to forward request events. Give class-qualified identifiers.
- `reconstructed_state_machine`: Follow **one started native async reader**
  from a fresh, uncached read, not the whole HTTP connection. The request's
  body can be marked consumed while its reader is still live. Use the supplied
  state and event vocabulary to model:
  1. Starting an uncached stream and reading from the transport: distinguish
     yielding a non-final chunk, yielding a nonempty final chunk, and yielding
     the end marker (which can be the first yield of an empty upload).
  2. A caller continuing iteration after each kind of yield, until exhaustion.
  3. Middleware forwarding a single message from each kind of yield: model
     what actually happens to that reader, any missing prompt close, and the
     later finalization of an abandoned reader. In stacked middleware, apply
     this lifecycle independently to each reader.
  4. A disconnect or cancellation while awaiting an incoming message.

  Cache replay and forwarding after an upstream drain are scenario controls;
  do not add transitions for paths that start no fresh reader. Do not add
  self-loops. Mark edges `present_healthy`, `present_buggy`, or
  `missing_recovery`. For a missing edge use the intended destination. Select
  `broken_invariant` from the supplied vocabulary.

## Observation and token key

`READER_SUSPENDED` and `READER_CLOSED` describe the started readers at the
end of the ASGI call (normal return or the stated application error), keeping
them alive so garbage collection cannot hide the difference. No test-owned
stream is left unfinished. A reader that exhausted normally or unwound on an
exception is also closed; the other tokens name the complete expected outcome
of their respective control paths:

- `CACHED_BODY_REPLAYED`: downstream sees the buffered bytes in one terminal
  event without another transport read.
- `EMPTY_END_FORWARDED`: downstream sees an empty terminal event without
  another transport read after dispatch exhausted the stream.
- `DISCONNECT_FORWARDED`: both downstream receives return disconnect after just
  one transport read, and the pending reader has closed.
- `RECEIVE_CANCELLED`: the blocked transport read unwinds on cancellation,
  its reader closes, and the application can still send the response.
- `BODY_CACHED`: both body calls return the same bytes without a second read
  of the body; the reader was exhausted by the first call.

Submit the JSON diagnosis only; this part does not ask for a repair.
