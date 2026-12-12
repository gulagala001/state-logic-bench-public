# Keep a database connection pool safe and usable

Design `ConnectionPool` in `solution.py` for a service that shares a limited number of database connections. Count unfinished opens against the physical limit. Never lend the same socket to two callers at once. Use available capacity for concurrent callers rather than making them take turns on one socket.

**Checkout.** Serve waiting requests in arrival order. Use a ready socket rather than making callers wait for a different, slower open. Reuse healthy sockets. Before lending a returned or pre-opened socket, it needs a health check started after the borrow request arrived; a successful connect started for current demand also counts. A dirty return still needs a successful transaction reset, not just a ping. Close broken returns and sockets that fail reset or validation. Transient driver failures shouldn't strand callers: keep trying while there's demand and time left.

**Cancellation and deadlines.** Resolve each borrow once. A waiting caller can withdraw or time out even while driver work is in flight. Never grant an expired or withdrawn request, and don't lose a slot when the driver eventually answers. The first withdrawal reason wins. Cancelling after a grant doesn't return the lease.

**Shutdown.** Draining rejects new and still-waiting requests. Close unborrowed sockets promptly, including late successful opens, but let active callers finish and close their sockets on return. Repeated drain signals are harmless.

**Driver boundary.** Use the standard library and `contract.py`. Borrow and physical socket IDs are unique. Callbacks run one at a time; driver results may arrive out of order, and results and returns may be redelivered. Ignore returns that aren't for the current lease. Driver operations report asynchronously, never inline; a close is synchronous and an open can't be cancelled. Clock ticks advance monotonic time independently of driver results. The coordination mechanism is yours to design.
