# Track A2 — Fix HTTP/1.1 `100 Continue` Write Ordering Under Buffered Bodies

## Symptom
When an HTTP/1.1 server connection uses vectored writes (`writev(true)`) and still has buffered response body bytes queued for a prior response on the connection, automatically emitting `HTTP/1.1 100 Continue` for a subsequent request carrying `Expect: 100-continue` corrupts the outgoing wire order (emitting `100 Continue` ahead of the previously buffered response body, or tripping the write-buffer ordering assertion in debug builds).

## Goal
Fix the HTTP/1.1 server response/interim-status write ordering so that:
- Whenever previous response body bytes are still queued to be flushed, `100 Continue` is written strictly **after** all previously buffered response bytes on the wire (for fixed-length, chunked, and multi-kilobyte bodies alike).
- When no response body bytes are queued, normal `100 Continue` emission, pipelined responses without `Expect: 100-continue`, and keep-alive flushing continue to work without regression.

Run tests offline with:
`cargo test --release --offline --locked --no-default-features --features http1,server --test <name>`
