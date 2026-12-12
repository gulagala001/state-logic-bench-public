# A1 — Reconstruct the zstd encoder's streaming completion behavior

Inspect the source in `workspace/` without changing it. Submit
`a1_submission.json` following `a1_schema.json`. Describe this checkout's
actual behavior, not the behavior you would implement.

- **`scenario_predictions`**: For each case in `a1_scenarios.json`, select its
  observable outcome and whether it violates the contract. For this exercise,
  a `Flush` or `Close` result (including an error) must not be delivered while
  an accepted block can still touch the destination. A drain must also report
  errors according to the applicable stream operation; no valid frame is
  promised when the operation fails.
- **`state_carriers`**: Identify source fields for the buffer accepting input,
  the input block handed to the encoder, the block handed to output, the
  independent encoding and output completion trackers, the two fields
  storing errors, and the pledged and counted input
  sizes. Use bare field names or dot-qualified identifiers such as
  `Type.field`.
- **`affected_entrypoints`**: Identify the operations for submitting a block
  in this streaming mode, reading from a source, flushing, closing and
  resetting. Use bare or dot-qualified method names.
- **`reconstructed_state_machine`**: Model the ordinary streaming pipeline
  with asynchronous encoding and the optional independent-block mode disabled.
  The states describe the stream and its current drain, not a new data type.
  Distinguish open/ready, a partial buffer, scheduled encoding, a write in
  flight, a drain in progress, and an error known while output is still
  pending. Distinguish return after an error with output still pending from
  return after the pipeline is quiet. For the diagram, the late-work
  completion edge ends in the same quiet error state; it does not mean the
  call returns again. `closed` means successful stream termination.

  Include buffering and handoff, a normal drain for each operation, an output
  failure during a drain, a source error while writing, a pledge mismatch
  with pending output, consumption of a prior source error by each drain call,
  and reset for reuse. To model the defective paths, include both what exists
  and what recovery is missing. Use `present_healthy` and `present_buggy` for
  observed edges, and `missing_recovery` for an edge that should exist but does
  not. Select the invariant broken by this base checkout.

Submit only the JSON diagnosis; do not submit a code patch for A1.
