# A1 — Reconstruct cyclic validation in Zod v4

Read the pinned checkout in `workspace/` without modifying it. Submit
`a1_submission.json` following `a1_schema.json`. Describe the checkout's actual
behavior, not a proposed fix.

- **`scenario_predictions`**: For each case in `a1_scenarios.json`, give the
  observed outcome and whether it violates the public contract. A caught
  failure may return its fallback; an uncaught reference that still reaches
  invalid data must report the error. A union requires a genuinely matching
  option. `REJECT_AT_EXPECTED_PATHS` is the rejection tied to the listed paths;
  use `REJECT` for union rejection without a path requirement. The three accept
  tokens distinguish ordinary acceptance, observed object identity, and a
  returned fallback.
- **`state_carriers`**: Give source identifiers for the context's schema/input
  lookup, the placeholder output and completion/issue data in each entry, the
  synchronous visit stack, the payload's check-suppression flag, and the
  async visit/dependency data. Use simple or dot-qualified identifiers.
- **`affected_entrypoints`**: Identify the operations that register an entry,
  wrap and complete a visit, distinguish a pending concurrent reference from
  a cycle or wait on it, run post-parse checks, and select outcomes for catch
  and union. Use simple or dot-qualified identifiers (omit any `$` constructor
  prefix when spelling a qualified name).
- **`reconstructed_state_machine`**: Model one recursive schema/input-object
  pair within a forward parse. An unfinished ancestor may be encountered
  again before any field issues or its own refinement outcome are known.
  `CYCLE_SKIPPED` describes a visit that encountered such a back reference
  while validating its descendants, not a new parse of the ancestor. Separate
  a locally clean result still contingent on such visits from a result safe to
  reuse as clean. Account for the ancestor completing successfully or failing
  (including a check after container parsing), and what a later visit to the
  dependent object does. Include ordinary issue recording and reuse, as well
  as a concurrent pending hit outside a cycle. The provisional and stale
  states are abstract: mark the relevant recovery edges even if the base has
  no stored representation of them. Use the supplied vocabulary and label
  edges `present_healthy`, `present_buggy`, or `missing_recovery`. Select the
  broken invariant.

Submit only the JSON diagnosis, not a code patch.
