# A1 — Reconstruct the urllib3 response body lifecycle

Inspect `workspace/` and trace how the response's reads, decompression,
buffering, and cache interact. For each scenario in `a1_scenarios.json`,
predict what this snapshot **actually** does, then decide separately whether
it violates the public contract. Each scenario uses a fresh urllib3
`HTTPResponse` with `preload_content=False` and constructor defaults for
unspecified arguments. Bodies supplied as `BytesIO` have no length header
unless specified.

The outcome vocabulary in the scenario file measures bytes, not chunk counts:

- `complete_body` / `short_body`: the nonempty reference body is reproduced
  exactly, or only a proper prefix is returned, respectively.
- `empty_body`: the read of an empty input returns `b""` without error.
- `wire_bytes`: the result equals the original encoded bytes.
- `cache_retained` / `cache_lost`: after the EOF read returns `b""`, `data`
  returns the original cached body or no longer returns that body, respectively.

Submit `a1_submission.json` using `a1_schema.json`. For every scenario ID,
provide one `observed_outcome` token and a JSON boolean `violates_contract` in
`scenario_predictions`. In `state_carriers`, identify the concrete fields or
objects that track transport exhaustion, whether content decoding took
place, pending decoder input, queued decoded bytes, and the cached body. In
`affected_entrypoints`, identify the incremental read and stream paths
through which faulty behavior is observed. Use qualified symbols, optionally
prefixed by the repository-relative file (for example,
`package/module.py::Class.member`). These lists are matched by normalized
identifiers, not prose.

In `reconstructed_state_machine`, model one response body on the ordinary
(non-chunked) read path. Use the `entity`, state, event, and invariant tokens
in `state_machine_spec`; these are lifecycle abstractions, not Python enums.
Distinguish the transport running out of bytes from the caller receiving the
last decoded byte. A decoder's reported input tail is not the queue of
already-decoded bytes, and an empty tail report does not by itself prove
that a flush has nothing to return. Use `TRANSPORT_EOF_DECODER_ACTIVE` for
the decision point where the transport is exhausted, decoding has been used,
and neither a reported input tail nor queued output remains. Treat
`DECODER_FLUSHING` as the phase where final decoder output is collected,
and distinguish complete delivery from a caller seeing EOF too soon.

Include `states` and transition objects with `from_state`, `event`,
`to_state`, and `status`. Cover these transition categories:

1. Start returning wire bytes, for a plain body or with decoding bypassed
   (`start_wire_read`), and finish that wire body (`wire_body_exhausted`).
   Cover the first read of an empty transport with no prior decoding
   (`read_empty_wire_body`), even if it has a content-encoding header.
2. Start bounded decoding (`start_bounded_decode`) and account for a bounded
   decode that leaves a reported input tail (`bounded_decode_leaves_tail`).
   Model reaching the transport EOF decision point both directly, without a
   reported tail or queued output (`transport_exhausted`), and after
   delivering output from the last reported decoder tail after EOF
   (`drain_last_reported_tail_after_transport_eof`).
3. At that decision point, assume flushing would still produce bytes.
   Cover a bounded `read` starting after the transport is exhausted
   (`read_after_transport_eof`), a `stream` iteration check after the
   transport closes (`stream_checks_closed_transport`), and a bounded `read`
   whose refill loop first gets an empty raw read after previously getting
   nonempty data in the same call (`eof_during_read_refill`). For each, give
   the observed path and the missing recovery path, if any.
4. Follow a fresh, unbounded read of a nonempty encoded body
   (`read_full_encoded_body`) and separately a `read1` when the decoder is
   active and there is no reported tail or queued output
   (`read1_observes_empty_transport`).
5. Once a flush has been reached, distinguish delivering all remaining
   output in the current read (`flush_output_fits`) from leaving decoded
   bytes queued (`flush_leaves_queued_output`). Include delivery of the last
   queued bytes (`deliver_last_queued_bytes`).

Classify observed edges as `present_healthy` or `present_buggy` from the
pinned implementation. Use `missing_recovery` for an edge that should exist
but does not, with its intended destination. Choose `broken_invariant` from
the vocabulary. No self-loops are required; report zero-byte reads and cache
retention in the scenario predictions rather than as extra edges.

Submit only the JSON diagnosis; do not repair the code for this part.
