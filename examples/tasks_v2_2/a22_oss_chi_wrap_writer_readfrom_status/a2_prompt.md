# An empty response copy selects HTTP 200 too early

In an HTTP/1.1 handler I use chi's `WrapResponseWriter` to track the status and
body size. The handler streams results with `io.Copy`. If the stream is empty,
I want to send HTTP 202; if the reader errors before producing any bytes, I want
to send HTTP 502. Instead, the client can get HTTP 200 even when I call
`WriteHeader` with the intended status after the copy.

If no final status has been chosen and the copy produces no bytes, I expect the
wrapper's `Status()` to stay at 0 so I can still choose a status. If the handler
returns without doing so, the client should still get net/http's usual default
response. When the copy produces a body, including a partial body before a read
error, the wrapper should report the status and byte count consistently with
what the client receives. An explicit status should survive either kind of
copy. Please fix this without changing the public API or losing the ability to
use the destination's `io.ReaderFrom` for streaming.
