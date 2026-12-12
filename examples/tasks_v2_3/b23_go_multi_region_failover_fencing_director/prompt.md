# Keep a multi-region control plane writable without losing confirmed changes
Build the Go director for a control-plane registry. Operators have one write primary at a time, but they need to read from their own region even when the WAN is broken.
After takeover, an old request arriving late or a former primary returning with unconfirmed local work must never overwrite the confirmed state, even after moving back to that region.
A replacement must have the complete confirmed registry before it can take writes. Waiting for a safe replacement is better than silently losing data.
A green health check does not rule out a blackholed write path. Sustained loss of the primary’s write service needs a bounded recovery whenever a healthy, up-to-date replacement exists.
A brief network wobble must not change primaries, and the return of a former primary must not cause an unsolicited move away from a working one.
Operators can ask for a graceful move while writes are in flight. Let good work finish without letting a stalled move hold the whole service indefinitely.
If the intended destination fails or the outage changes during a move, recover service where it is safe rather than leaving both regions stuck behind the drain.
Local reads should remain useful during loss of write service. A historical answer is fine if it is marked as such; never present tentative work or stale data as current.
Ordinary writes should keep working with healthy regions or just a failed backup. After takeover or an explicit move back, ordinary reads and writes should work again.
`contract.go` is the host boundary for time, regional traffic, replication deliveries, and operator requests. Implement the director in `solution.go` using the Go standard library.
