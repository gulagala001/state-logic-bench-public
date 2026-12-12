# A2 — WebSocket clients are left connected when a server stops

When I stop my threaded WebSocket server or leave its context manager during
an application restart, it stops accepting TCP connections, but existing
clients can sit waiting without ever receiving a WebSocket close frame.
Handlers waiting for another message can stay blocked, and the server can
report that shutdown is finished while handlers are still cleaning up.

I expect a normal “going away” close by default, or the configured close
code and reason. A client that doesn't acknowledge the close shouldn't hold
up connection teardown past the configured close timeout. A client whose
upgrade is still awaiting a decision when the server stops should get a
service-unavailable response, not a new session. When I stop listening but
choose to let existing sessions finish on their own, those clients should
still be able to exchange messages, and shutdown should wait for them to
finish. The asyncio server already handles these shutdown cases; that
behavior should not change.

Submit a unified diff against the supplied checkout.
