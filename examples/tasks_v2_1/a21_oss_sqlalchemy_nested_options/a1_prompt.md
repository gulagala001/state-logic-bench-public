# A1 — Reconstruct how a Session acquires a bind under SAVEPOINTs

Inspect the pinned SQLAlchemy source in `workspace/` without changing it. Use
`a1_scenarios.json` and `a1_schema.json` to write `a1_submission.json` with these
four fields:

- `scenario_predictions`: Give one `observed_outcome` token per scenario for
  the pinned implementation on SQLite. Set `violates_contract` if that result
  contradicts the Session API contract: per-request connection options are
  applied on first procurement only, and an option request on an established
  connection warns and leaves its options alone. The direct Core Connection
  API is not subject to the Session's reuse rule.
- `state_carriers`: Give the concrete source identifiers for the Session's
  current transaction and current nested transaction, the enclosing link and
  nested marker on a transaction, the per-transaction bind cache, and the
  option mapping on the Core connection.
- `affected_entrypoints`: Give qualified source identifiers for the public
  Session connection request, the Session's dispatch to the transaction, the
  transaction's per-bind acquisition, logical and physical savepoint creation,
  Core option application and the dialect's transactional characteristic
  check, and transaction rollback and restoration of the enclosing scope.
- `reconstructed_state_machine`: Follow one Session/Engine bind with no
  pending ORM changes or externally managed connection. Use the supplied
  `session_bind` states, events and invariant vocabulary. These states model
  bind ownership, not the transaction-state enum. In a root scope, `ROOT_UNBOUND`
  also includes the case before the Session has autobegun. The two unbound
  nested states describe a logical savepoint whose own bind is not yet enrolled:
  `NESTED_UNBOUND` has no enclosing holder and `NESTED_UNBOUND_ENCLOSING_BOUND`
  has one. `NESTED_BOUND` has acquired the bind and its physical savepoint.

  Cover entering a logical savepoint from an unused and a bound root. Model
  first token and isolation requests in the root and under an entirely unused
  savepoint chain (one nested state suffices at either depth). For the first
  nested isolation request, include what the failed call leaves behind as well
  as the intended successful edge. From a savepoint with only an enclosing
  holder, cover optioned and optionless requests. Use `repeat_token_request`
  for a token request from a scope that already holds the bind. Distinguish
  repeat requests from a direct token change on the acquired Core connection.
  Finally, as in the rollback scenario, cover rolling back the only savepoint
  to its bound root and committing the root. The repeat and direct cases may
  preserve bind state even when their observable effects differ; no separate
  loop for pushing a second unused logical savepoint is needed.

  Mark each edge `present_healthy`, `present_buggy`, or `missing_recovery`.
  For a missing edge, use its intended destination. Select the
  `broken_invariant` from the supplied vocabulary.

### Reading outcome tokens

For each connection scenario, count callbacks and warnings through the final
request, and if it succeeds read the effective options and run `SELECT 42` on
the returned connection. `ONE_EVENT`, `TWO_EVENTS`, and `THREE_EVENTS` count
`set_connection_execution_options` callbacks across the whole scenario,
including setup. Each callback records an **attempt**; it need not mean the
dialect accepted the option. `WARN` means exactly one ignored-options warning;
other tokens mean none. The token words `FRESH_TOKEN`, `ORIGINAL_TOKEN`, and
`CHANGED_TOKEN` refer to the final logging token. `NONDEFAULT_ISOLATION` means
actual `READ UNCOMMITTED`; `ISOLATION_REJECTED` means the request raises
`InvalidRequestError` for altering isolation during an active transaction,
with no connection returned and no query result. In all other connection
scenarios, the query returns `42` and actual isolation is `SERIALIZABLE` unless
the token says `NONDEFAULT_ISOLATION`. `OUTER_WORK_ONLY` means only
`outer-before` and `outer-after` are committed, in that order.

Submit the JSON diagnosis only. Predict the behavior of the supplied source,
not the implementation you would write to fix it.
