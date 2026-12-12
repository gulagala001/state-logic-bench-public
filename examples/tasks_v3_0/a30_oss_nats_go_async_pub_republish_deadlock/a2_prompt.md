# A2 — A retry from a publish error handler never returns

Our Go application publishes to JetStream asynchronously. When a publish
acknowledgement misses its deadline, the error handler retries on the same
publisher. The retry can stop making progress even though the connection
is still live. We see this with both the current and legacy JetStream APIs.

Repair the client so the handler can submit another asynchronous publish.
The original timeout must still be reported; timely acknowledgements and
completion of other outstanding publishes should keep working as usual.
