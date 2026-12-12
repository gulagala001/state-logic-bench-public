# A2 — A synchronous WebSocket can hang during shutdown

I'm using a synchronous WebSocket client. When the peer goes quiet, the client
can stay blocked waiting for incoming data. If my application starts shutting
down after an interrupt signal, or another thread tries to close the connection,
shutdown can get stuck waiting for the peer to send something or disconnect.
I've also seen a connection attempt hang during cleanup instead of reporting
that it timed out.

I expect those operations to finish once the connection is being torn down,
even if the peer stays silent. Normal message exchange and a clean closing
handshake should still work.

Submit a unified diff against the supplied checkout.
