# WebSocket client crashes while following a redirect with an agent

I'm using `new WebSocket(url, { agent, followRedirects: true })` with an
`http.Agent` and a `ws://` URL. The server answers with an HTTP 302 pointing
at `wss://`. The connection attempt fails with `ERR_INVALID_PROTOCOL`, but
neither my `error` listener nor my `close` listener is called. Instead an
uncaught exception can bring down the Node process, even though both listeners
are registered. I also see this when the incompatible destination is reached
only after another redirect.

For that connection attempt I expect a WebSocket `error` with the protocol
failure, followed by `close`, without an `open` event. The client should be
`CLOSED` when `close` fires. If I pass an incompatible agent for the very first
URL, `new WebSocket(...)` should still throw synchronously so the caller can
catch it. Valid connections and redirects should keep working.

Submit a unified diff against `workspace/`.
