# A1 — Reconstruct the DEFLATE writer lifecycle

Inspect the pinned source in `workspace/` without modifying it. Submit an
`a1_submission.json` conforming to `a1_schema.json`. Describe what the pinned
code does, including behavior that differs from the expected contract.

- **`scenario_predictions`**: For each experiment in `a1_scenarios.json`, give
  the `observed_outcome` and say whether it `violates_contract`. On a healthy
  writer, `Flush` makes pending input readable without ending the stream. After
  a successful `Close`, a repeat `Close` should succeed without emitting bytes;
  `Write` and `Flush` should return errors without panicking. A destination
  error reported by `Close` should be returned by later calls until `Reset`.
  Reset should let the writer produce a fresh, independent stream on the new
  destination. In the experiments the sink delegates to a buffer until failure
  is enabled, then returns `(0, errSink)` from every attempted write. Recover
  panics only to observe them; each post-close experiment uses its own writer.
- **`state_carriers`**: Identify the compressor's operation error, sync and
  end-of-input flags, and the bit writer's error and destination. Give Go
  identifiers, qualified by the declaring type where names collide.
- **`affected_entrypoints`**: Identify the compressor operations behind
  `Write`, `Flush`, `Close` and `Reset`, and the bit writer operation used to
  emit the final block. Give Go identifiers, bare or dot-qualified.
- **`reconstructed_state_machine`**: Use the supplied states and guarded
  events. `CLOSED` means the stream was finalized successfully, regardless of
  whether the code enforces that state. Distinguish `ERRORED` (later operations
  see a recorded operation error) from `ERRORED_UNLATCHED` (a failed close with
  no operation error recorded). `RESET` is the fresh, usable state just after
  resetting to a healthy destination, before writing to the new stream.
  Include healthy writes, flushes and finalization; failures while draining
  buffered input and while emitting the final block; and what repeated calls
  do in each terminal or error state. For `write_small`, use a short nonempty
  write in `NoCompression` mode with space in the input buffer. For a panic
  recovered by the caller, classify the state by whether the stream remains
  finalized or has an operation error, not by whether transient flags changed.
  Show recovery by `Reset` and a write after reuse. Label actual edges
  `present_healthy` or `present_buggy`, and select the broken invariant.

Submit only the JSON diagnosis, not a patch.
