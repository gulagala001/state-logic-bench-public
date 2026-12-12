# A1 — Reconstruct chi's HTTP response accounting

Inspect the pinned Go source in `workspace/` without changing it. Submit
`a1_submission.json` conforming to `a1_schema.json`. Describe the behavior of
this checkout, not the behavior you would implement in a fix.

- **`scenario_predictions`**: Match each experiment in `a1_scenarios.json` to
  an outcome token and say whether it `violates_contract`. Tokens describe the
  wrapper's status and byte count at the end of the experiment (or at both
  specified checkpoints for the tee case). `UNSET` means `Status()` is 0;
  `ZERO` and `TWO` count body bytes. If the wrapper hasn't committed a final
  status, an empty transfer or an error before any body bytes must leave the
  handler free to choose a status. A nonempty transfer should commit the default
  status if none was selected, even if it also returns a read error. The first
  final status wins. Ignore the status that a real server might send when the
  handler returns; these observations are taken inside the handler lifecycle.
  The fixture uses HTTP/1.1 and a destination with `http.Flusher`,
  `http.Hijacker`, and `io.ReaderFrom`. The destination's `ReadFrom` writes the
  bytes it reads through its own `Write`, which selects 200 if not already set.
- **`state_carriers`**: Identify the Go fields for final-header commitment,
  recorded status, and counted body bytes.
- **`affected_entrypoints`**: Identify the Go methods for the selected copy
  path, explicit header selection, body writes, and flushing, plus the helper
  ordinary writes use to ensure a default status. Use bare or dot-qualified
  Go identifiers, qualified by declaring type when the name is ambiguous.
- **`reconstructed_state_machine`**: Use the supplied vocabulary to model a
  single wrapper, ignoring informational headers and discard mode. Here
  `EXPLICIT` denotes a final non-200 status chosen by the caller; `DEFAULT`
  denotes an implicitly selected 200. `NO_BODY` has zero counted bytes and
  `WITH_BODY` has a positive count. Use nonempty writes for `write_body`.
  Include the outcomes of an empty copy and of a read error before or after
  transferring bytes, for an initially uncommitted wrapper on the ordinary
  path without a tee. Include explicit header selection and an empty copy
  before and after commitment, writes after the empty copy, attempts to select
  a final status again, a flush from the initial state, and empty and nonempty
  copies from the initial state when a tee is set. Judge each edge from its own
  starting state: an earlier buggy transition doesn't make a later transition
  buggy by itself. Mark actual edges `present_healthy` or `present_buggy`, and
  absent contract-preserving alternatives `missing_recovery`. Select the
  invariant the pinned behavior breaks.

Submit only the JSON diagnosis, not a patch.
