# Outbound connections stay open after cancellation

When an async caller cancels an outbound TCP connection right as it finishes
connecting, the caller gets a cancellation error and no stream, but the peer
can still see the connection sitting open. The same thing can happen when the
TLS handshake finishes as the caller cancels. Repeating this under load leaves
open sockets behind and can exhaust file descriptors.

A cancelled connection should close promptly even at these boundaries. Calls
that are not cancelled should still be able to connect and use the stream as
usual.
