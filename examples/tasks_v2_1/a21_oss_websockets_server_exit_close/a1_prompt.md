# A1 — Reconstruct a WebSocket server's shutdown lifecycle

Read the pinned `workspace/` without changing it. Submit `a1_submission.json`
using `a1_schema.json`. Diagnose the **as-is** implementations, not a repair.

- `scenario_predictions`: For each scenario, give the `observed_outcome`
  token and whether it `violates_contract`. The expected default shutdown
  stops accepting, rejects a still-pending default upgrade, closes open
  sessions with “going away”, and waits for their handlers to return. A
  listener-only stop should leave established sessions usable but still wait
  for them to finish. A completed close handshake and handler completion are
  separate observations. Use the token definitions below.
- `state_carriers`: Identify concrete source identifiers for the threaded
  listener, the threaded mechanism that wakes its accept loop on POSIX, the
  underlying asyncio listener, the asyncio registry tying connections to
  their handler lifetimes, the asyncio task that starts shutdown and the
  waiter that signals completion, and the protocol field that carries the
  WebSocket state (shared by both backends).
- `affected_entrypoints`: Identify the deployment-facing entrypoints for the
  threaded accept loop, explicit stop and context exit, the asyncio stop
  request and wait for completion, and the opening-handshake implementation
  on each backend. Qualify names shared across backends.
- `reconstructed_state_machine`: Model one focal connection in relation to
  its listener and handler; this isn't a product of all connections. Include
  the states used by the edges below. Mark edges `present_healthy`,
  `present_buggy`, or `missing_recovery` (give the intended destination of a
  missing edge). Select `broken_invariant` from the provided vocabulary.

## State-machine scope

Cover these lifecycle boundaries with the supplied vocabulary. Close dispatch
is a separate step from acknowledgment, even if the close handshake finishes
quickly. The default stop event includes any close dispatch for a session
that was already open at the time of the stop. Do not include no-op self-loops
or model teardown after an HTTP rejection. For the wait-for-handler edges,
assume the application handler is held in cleanup after the wire has closed. `SHUTDOWN_COMPLETE` means
an orderly return after that handler finishes, not merely listener closure.

1. A normal opening upgrade while the listener is running. Also model the
   listener stopping while an upgrade is pending, then the outcome of the
   pending default upgrade on each backend. For threaded shutdown, include
   any missing recovery at that upgrade boundary.
2. Default shutdown with an open session on each backend (threaded context
   exit uses the same event), and the asyncio listener-only stop with an open
   session. For default threaded shutdown, include any missing close dispatch.
3. Close acknowledgment for a server-initiated close during shutdown, and
   peer-initiated normal close of an open session both while listening and
   during asyncio listener-only drain. Treat the wire-close states as
   having a handler still alive.
4. Shutdown with the wire already closed and the handler still running:
   contrast the two backends, including any missing wait in threaded shutdown.
   Model handler return as a separate edge from the shutdown wait.

## Outcome tokens

- `GOING_AWAY_HANDSHAKE`: client received and answered a 1001 close frame;
  the handler observes the close instead of receiving another message.
- `OPEN_AFTER_STOP`: the accept loop is stopped but the connected client
  receives neither a message nor a close during the bounded receive probe.
- `UPGRADE_ACCEPTED` / `UPGRADE_REJECTED_503`: the held opening request is
  accepted as a WebSocket or rejected with HTTP 503, respectively.
- `RETURNED_WITH_HANDLER_RUNNING` / `WAITED_FOR_HANDLER`: shutdown completed
  before the cleanup gate was released, or remained pending until release
  and then completed, respectively.
- `PEER_CLOSE_HANDSHAKE`: a peer-initiated 1000 close is acknowledged, without
  stopping the listener.
- `LISTENER_STOPPED`: the empty server stopped accepting, and a repeated stop
  returned normally.
- `DRAINED_AFTER_PEER_CLOSE`: after the listener stopped, the connection
  still carried a request and reply, and shutdown completed after peer close.
