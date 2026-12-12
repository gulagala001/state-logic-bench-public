# A1 — Reconstruct the read cursor of a chained `Buf`

Inspect the pinned `bytes` source in `workspace/` without changing it. Submit
`a1_submission.json` conforming to `a1_schema.json`. Explain what the pinned
code actually does, not what you would change.

- **`scenario_predictions`**: Match each experiment in `a1_scenarios.json` to
  an `observed_outcome` and state whether that behavior `violates_contract`.
  A vectored view need not expose all unread bytes, but concatenating its
  reported slices must give a prefix of the unread stream, from the current
  cursor with no gaps. Viewing does not consume bytes. Unless indicated
  otherwise, each slice in a constructor is a plain `&[u8]`. `Window(data, k)`
  is a `Buf` whose `remaining()` counts its entire unread suffix, whose
  `chunk()` exposes up to the first `k` bytes of that suffix, and which uses the
  trait's default `chunks_vectored`. Advancing a Window drops bytes from that
  suffix, not just from its exposed chunk.
- **`state_carriers`**: Identify the two stored child buffers and the per-call
  local carrying the number of output slots filled. Give Rust source
  identifiers (bare or qualified, such as `Owner::member`).
- **`affected_entrypoints`**: Identify the chained buffer's vectored view,
  cursor update, total unread length, and scalar view, plus the trait's
  default vectored view used by Window. Qualify method names to distinguish
  the chain implementation from the default.
- **`reconstructed_state_machine`**: Model one `Chain` by where its unread
  cursor is: in the first child, in the last child after the first is empty,
  or exhausted. A chain may start in any of those states. Use the supplied
  guarded view and advance events. “Full slots” means at least one slot and
  the first child's view fills them all. “Spare slots” means at least one
  slot is left after that view; those events assume the last child also has
  unread data. “To first boundary” and “across first boundary” leave data in
  the last child; “to end” consumes all remaining data. For views in the
  last-child and exhausted states, use the generic “with slots” event.
  Show the actual cursor transitions, including view self-loops and their
  healthy or buggy status. Select the invariant that the base code breaks.

Return only the JSON diagnosis, not a patch.
