# A1 — Reconstruct quic-go’s connection send flow control

Inspect the pinned Go checkout in `workspace/` without changing it. Submit
`a1_submission.json` conforming to `a1_schema.json`. Diagnose what the pinned
code does, not what a repaired version should do. Do not submit a patch.

- **Scenario predictions.** For each experiment in `a1_scenarios.json`, give
  the outcome token and whether the trace violates the send-side contract
  below. Each experiment starts with a fresh framer and connection flow
  controller. A pass calls the stream frame assembly routine, then drains
  any queued control frames with ample room; there is no loss or retransmission.
  Passes may be forced even when the regular send loop would have no work.
  `CONNn` is `DATA_BLOCKED` with limit n; `STREAMn` is `STREAM_DATA_BLOCKED`
  with limit n; `DATAn` is a STREAM frame carrying n bytes; `FIN` is a
  STREAM frame with FIN set. `PING` is a PING frame. `READY` means the framer
  still reports work after the drain; `NONE` means no frames and no such work.
  `_AND_` joins observations in one pass; `_THEN_` separates passes. `Write`
  refers to the ordinary buffered stream write, not credit reservation by
  `TryWriteAll`. Unless stated otherwise the pass has room for all eligible frames.
- **Contract.** Zero is a valid advertised connection limit. When packet
  assembly sees eligible demand at an exhausted connection limit, the sender
  should generate a first `DATA_BLOCKED` at that limit, without generating
  another at the same limit merely because packet assembly runs again. Idle
  work, such as a PING or a FIN without stream bytes, should not start the
  notification. A pass that cannot even inspect a ready stream need not notice
  that stream's demand yet. An increased MAX_DATA grants connection credit
  without increasing any stream's own limit; unchanged or smaller values must
  not open credit. Rejecting 0-RTT discards the old send state.
- **Source identifiers.** Give the fields carrying the connection's sent-byte
  total, send limit, and last reported limit, and the framer's runnable and
  connection-blocked stream bookkeeping. Give the entrypoints for creating and
  resetting connection-side accounting, checking whether a blocked limit is
  newly reportable, assembling stream frames, classifying/parking streams, and
  processing a peer's connection credit update at the framer. Use bare Go
  identifiers or dot-qualify them by declaring type.
- **State machine.** Model one stream together with the connection's send
  accounting, using the supplied vocabulary. `IDLE` means no pending application
  bytes. `READY` means queued for a stream assembly attempt, not necessarily
  permitted to send bytes yet. `CONN_WAIT` means parked by connection flow
  control; `STREAM_WAIT` means waiting for stream credit rather than parked for
  MAX_DATA. `SILENT` and `NOTIFIED` track the **connection** notice at the current
  limit, not a stream notice. Credit states have remaining connection credit.
  Use `pack_with_stream_credit` and `pack_without_stream_credit` for the first
  full-budget assembly from `ZERO_READY` in those two stream-credit conditions.
  `pack_exhausting_credit` sends bytes and runs out of connection credit with
  bytes still pending and stream credit left; `pack_draining_write_with_credit_left`
  consumes the remainder of a write, leaving connection credit. Include idle,
  FIN-only, and failed `TryWriteAll` passes; buffering, the below-minimum pass,
  both first attempts at zero, and a repeated pass while connection-parked. Also
  include increasing MAX_DATA from both kinds of zero-limit waiting, both
  increasing and non-increasing MAX_DATA for a connection-parked stream,
  MAX_STREAM_DATA once only the stream cap remains, exhaustion and draining at
  positive limits, and 0-RTT rejection after a positive-limit report. Classify
  replay of a non-increasing MAX_DATA by whether it correctly leaves the stream
  parked, independently of any earlier missing notification. Use
  `present_healthy` and `present_buggy` for the actual transitions, and
  `missing_recovery` for the absent contract-preserving alternatives at the
  first full-budget attempts at zero. Select the broken invariant.
