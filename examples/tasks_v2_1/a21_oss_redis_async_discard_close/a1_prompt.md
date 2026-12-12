# A1 — Reconstruct the async Redis connection lifecycle

Read the pinned source in `workspace/`. For each input in `a1_scenarios.json`,
trace what this snapshot **actually** does, then decide whether that result
violates the public contract. Do not assume that the documented behavior
already holds. Do not modify the code.

Submit `a1_submission.json` using `a1_schema.json` with all four fields:

- `scenario_predictions`: Give one `observed_outcome` token for every scenario
  ID and a JSON boolean `violates_contract`.
- `state_carriers`: Name the runtime state behind the observations: the async
  stream and its close deadline, the reconnect marker, node pool membership,
  transaction connection and WATCH state, and the cluster's topology and seed
  state.
- `affected_entrypoints`: Identify the paths that exercise handshake cleanup,
  node reconnect/disposal, cluster command retry, transaction recovery, node
  close fan-out, explicit cluster close, and first-initialization cleanup.
  For both identifier lists, use repository-relative file paths or qualified
  source symbols such as `package/module.py::Class.member`, not prose.
- `reconstructed_state_machine`: Use `state_machine_spec` for the entity,
  state names, events, and `broken_invariant` token. These are lifecycle
  abstractions, not source enums. Model both an individual socket and the
  cluster-wide cleanup operation. A detached socket is no longer usable; that
  does not imply its transport has finished closing. A settled close attempt
  may have ended in an error.

For the state machine, submit `states` and transition tuples with `from_state`,
`event`, `to_state`, and `status`. Mark each edge `present_healthy`,
`present_buggy`, or `missing_recovery` according to the **pinned** code. For a
missing recovery, give the source, event, and destination that should exist;
do not label that edge as already healthy. Cover these transition categories:

1. Socket establishment (`open_socket`), successful handshake
   (`handshake_succeeds`), and rejected handshake (`handshake_rejected`).
2. Marking an idle socket and taking it from the pool (`mark_idle_socket`,
   `checkout_marked_socket`); reading an in-flight reply with the reconnect
   mark set and entering cleanup before returning the connection to the pool
   (`receive_reply_with_reconnect_mark`, `begin_post_reply_cleanup`).
3. A retryable transaction rejection without WATCH
   (`retryable_transaction_rejection`), and loss of an acknowledged WATCH
   when the old socket closes normally (`lose_acknowledged_watch_with_normal_close`).
4. Discarding the old socket (`discard_socket`): account for both the actual
   close path and any missing path that detaches and starts closing without
   waiting for the peer. Trace what happens when the wait finishes normally
   (`discard_close_finishes`) or hits its configured deadline
   (`discard_close_deadline_expires`).
5. Successful first initialization (`first_initialize_succeeds`), and entry
   to cluster cleanup on explicit close (`aclose`) or a failed first
   initialization (`first_initialize_fails`).
6. Successful topology-node close (`topology_closes_succeed`). For topology
   close errors, consider both whether another node is still closing
   (`topology_close_fails_with_peers_pending`) and whether no other attempt
   is pending (`topology_close_fails_with_no_peers_pending`). Include the
   observed and missing paths where peers are pending, and how that pending
   work would settle (`remaining_topology_closes_settle`).
7. Continuing cleanup after topology success **and** after topology error
   (`continue_cluster_cleanup`): model the effect on the seed phase and any
   missing recovery path. If cleanup reaches the seeds, trace normal
   completion (`seed_closes_succeed`) and a close error when there is only
   one seed (`single_seed_close_fails`).

No no-op self-loops are required. Use the scenario predictions to report
caller-visible results such as which error won or whether a command replayed.
Submit the diagnosis only; the repair belongs to A2.
