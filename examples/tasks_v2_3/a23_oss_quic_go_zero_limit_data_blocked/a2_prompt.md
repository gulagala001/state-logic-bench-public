# QUIC sender stalls when the peer advertises zero connection credit

When a QUIC peer advertises an initial connection-wide data limit of zero,
an application write to an otherwise writable stream stalls. No stream payload
reaches the peer, which is expected at that limit, but the peer never receives
`DATA_BLOCKED` with offset 0 either. A peer waiting for notice before granting
more credit can leave the transfer stalled indefinitely.

Fix this behavior without sending stream payload beyond the advertised limit.
An idle connection should not report a block. Exhausting a positive connection
limit should still report the correct offset, and repeated attempts at the same
limit should not generate fresh duplicate notices. When the peer grants more
connection credit with `MAX_DATA`, pending data should resume without the
application having to write it again.
