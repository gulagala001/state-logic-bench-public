# A2 — Fix streaming zstd completion on errors

I stream data into a zstd encoder configured for asynchronous compression.
When the input reader fails partway through a stream, a subsequent `Flush` or
`Close` reports an error, but the destination can still receive compressed
bytes after the call returns. I can also reproduce this with `Close` when the
size supplied via `ResetContentSize` does not match the input. Our application
hands off or closes the destination as soon as the call finishes, so it can
observe truncated output or race with a late write.

Make the completion guarantee hold on error as well as on success: in-flight
work must settle before either call returns, and failures must still be
reported. Preserve normal streaming, encoder reuse, and one-shot compression.
Submit the source changes as a unified diff against `workspace/`.
