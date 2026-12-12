# A1 — Reconstruct the HTTP/1.1 connection lifecycle in Tornado

Inspect the pinned source in `workspace/` without changing it. Use
`a1_schema.json` to write `a1_submission.json` with all four fields:

- `scenario_predictions`: Choose the `observed_outcome` token for each
  scenario **on the pinned checkout**, not on a repaired version. `EOF`
  means the read ends with no further HTTP message. `RESPONSE_SERVED`
  means the request or client-mode read finishes with a valid final response.
  Set `violates_contract` by comparing with the behavior operators want:
  the idle limit should bound only the wait for the first byte, and a
  separate total header limit should then apply until the header block is
  complete. The server should accept an explicit header limit and allow one
  minute for headers if omitted, without changing its idle limit. As with
  the server, a low-level caller should be able to supply both limits, but
  a low-level header limit on its own should still bound the entire wait.
  Body, keep-alive, and explicit close behavior should otherwise be unchanged.
- `state_carriers`: Give concrete source identifiers for the HTTPServer's
  stored connection parameters, the header timeout value used by the reader,
  the pending header read, the stream's incoming byte buffer, the body
  timeout saved by a connection, the close-after-message decision, and the
  future for response write completion.
- `affected_entrypoints`: Name the HTTPServer configuration and incoming
  stream entrypoints, the parameter constructor, the server's per-stream
  request loop, and the connection's public read method and the routine that
  waits for and parses headers. Use qualified identifiers where needed.
- `reconstructed_state_machine`: Follow one attached server-side HTTP/1.1
  connection, from waiting for a request through possible reuse or closure.
  Use the vocabulary in `a1_scenarios.json`. For an incomplete block, an
  *original* budget began before any bytes arrived; a *new* budget would
  start with the first byte. Separate these cases in the model. Include:
  1. The first bytes arrive but do not complete the headers. Model the actual
     budget selection and any missing transition needed to meet the intended
     contract. Show what happens on deadline expiry both before the first
     byte and with incomplete headers.
  2. Complete headers arrive either all at once or after an initial fragment.
     After parsing, distinguish body-less requests from requests with a body;
     cover successful body completion and body timeout.
  3. The response finishes on a reusable connection or one that must close.
     Treat a new header wait after a keep-alive response as the same waiting
     state as for the first request.

  Limit the model to those cases; do not add self-loops for unrelated events
  or model a separate client-mode machine. Include the states used by your
  edges. Mark each edge `present_healthy`, `present_buggy`, or
  `missing_recovery`; if an edge is missing, show its intended destination.
  Classify each deadline edge by its trigger as well as its destination,
  using the server contract above.
  Select `broken_invariant` from the supplied vocabulary.

Submit the JSON diagnosis only; this part does not ask for a repair.
