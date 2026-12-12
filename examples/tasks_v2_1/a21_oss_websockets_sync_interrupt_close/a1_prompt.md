# A1 — Reconstruct the lifecycle of a synchronous WebSocket connection

Inspect the pinned `websockets` source in `workspace/` without changing it.
Use `a1_schema.json` to write `a1_submission.json` with all four fields:

- `scenario_predictions`: For each scenario, give the `observed_outcome` on
  the **pinned** implementation and mark `violates_contract` if it breaks the
  expected behavior. Use the transport conditions as stated, rather than
  assuming local socket teardown behaves the same way on every platform.
  `STALLED_UNTIL_PEER_EOF` means the call has not finished after its own
  deadline or failure, and finishes only when the fixture releases the read
  with peer EOF. The other tokens describe outcomes before that rescue.
- `state_carriers`: Name the concrete source identifiers for the protocol
  lifecycle state, underlying transport, background reader thread, incoming
  message assembler, closing deadline, and saved receive-side exception.
- `affected_entrypoints`: Name the synchronous client opening path, the
  application message receive, send and close entrypoints, and the internal
  entrypoints for background input, the write/close coordination, and transport
  teardown. Use source identifiers, qualified where useful.
- `reconstructed_state_machine`: Use the supplied `sync_websocket_connection`
  vocabulary to model one client and its reader, not just the protocol enum.
  `CLOSED_READER_PENDING` distinguishes protocol closure from worker exit;
  `TERMINATED` means both the protocol and its background reader have finished
  shutting down. Include every state used by the following categories:
  1. A successful opening handshake, and a parsed HTTP rejection on a
     keep-alive peer (model rejection through cleanup as one edge).
  2. The start of an established closing handshake, both through a local
     close and through receipt of the peer's Close frame.
  3. Peer transport EOF while open or while closing, and peer EOF that
     releases a reader still pending after protocol closure.
  4. Forced local transport teardown on opening timeout, unrecoverable
     write failure while open, or closing timeout. Model protocol closure
     separately from reader exit in each case; for the teardown edge, stop
     at protocol closure with the reader still pending.
  5. After forced teardown while input is idle, account for whether the
     pending reader can reliably exit without any further bytes or EOF from
     the peer on a transport with the stated behavior.

  For each edge use `present_healthy`, `present_buggy`, or `missing_recovery`.
  For a missing edge, give its intended destination. Choose `broken_invariant`
  from the supplied vocabulary. Routine data transfer, ping/pong, per-call
  receive timeouts, and idempotent close are not required state-machine edges.

Submit the JSON diagnosis only; this part does not ask for a repair.
