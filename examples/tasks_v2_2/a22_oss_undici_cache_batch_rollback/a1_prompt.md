# A1 — Diagnose the lifecycle of an Undici named cache

Inspect the pinned Undici source in `workspace/` without changing it. Submit
`a1_submission.json` matching `a1_schema.json`. Predict the behavior of this
checkout, not what a corrected checkout should do. Use Undici's exported
`caches`, `Request`, and `Response`, not Node's globals.

- **`scenario_predictions`**: For each case in `a1_scenarios.json`, select the
  observed outcome and mark whether it violates the public contract. All
  observations are after the relevant promises settle. Handles for the same
  name (including later opens and storage lookups) should see the same entries.
  A rejected refresh must leave the same responses in the same order without
  publishing any of its new entries. Writes and failures for one name must not
  affect another name. Rejection itself is not a violation in the failure cases.
- **`state_carriers`**: Name the concrete source identifiers for the
  storage-level registry, the per-handle store, and the two pieces of temporary
  bookkeeping for restoring prior entries and checking for duplicates within a
  batch. Use simple or dot-qualified identifiers, omitting the `#` on private
  names (e.g. `Owner.member`).
- **`affected_entrypoints`**: Identify where a named handle is obtained, where
  a storage-level lookup delegates to a handle, the bulk refresh operation,
  the operation that applies the batch, and the cache query used for batch
  duplicate matching. Use the same identifier notation.
- **`reconstructed_state_machine`**: Model one name, without deleting the name
  from CacheStorage. Use `shared_ready` for the steady state where all views
  agree even when the cache is empty. Distinguish the fetch/validation phase
  (`preparing_batch`) from application of the operations (`applying_batch`).
  `batch_failed` is the point at which application has thrown but recovery has
  not yet run; distinguish this from rejection during preparation. A
  `split_views` state means subsequent operations need not see one another's
  changes, even if the views are both currently empty.

  Include initial and repeated opens, ordinary writes, both paths from
  preparation, both paths from application, and the recovery behavior after an
  application failure. Also account for later writes and opens in any divergent
  state you observe. Use `present_healthy` or `present_buggy` for observed
  transitions and `missing_recovery` for a recovery edge that should exist but
  is absent. Select the invariant broken by the base checkout. The vocabulary
  supplies candidate terms, not transitions.

Submit only the JSON diagnosis, not a patch.
