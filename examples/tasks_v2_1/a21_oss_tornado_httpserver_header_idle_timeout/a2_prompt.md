# A2 — Separate idle and header time limits for HTTP/1.1

I want to keep HTTP/1.1 connections available for reuse, but I don't want
an incomplete request to tie up a connection for as long as a silent one.
Right now I can't set those limits independently on `HTTPServer`.

Keep `idle_connection_timeout` as the time allowed for a new connection,
or a keep-alive connection between requests, to receive the first byte of a
request. Let me set `header_timeout` independently, in seconds. It should
limit the total time from that first byte until the headers are complete,
not give each additional fragment a fresh allowance. Close the connection
if either limit expires. A request that meets both limits should still work,
and the header limit shouldn't affect the time allowed for its body.

Existing server calls should keep working without passing a new option.
Keep the one-hour idle default and use 60 seconds for headers if
`header_timeout` is omitted or None. For callers using
`HTTP1ConnectionParameters`, support an optional `idle_connection_timeout`
with the same first-byte meaning. If that option is omitted or None, any
`header_timeout` should still cover the entire wait for headers, including
the wait for the first byte.

Submit a unified diff against the supplied checkout.
