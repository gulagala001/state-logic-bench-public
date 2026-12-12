# Run our event log with a second copy we can trust

Several producers use this spool on the same machine. Keep the starter's CLI
and the separate replica's wire contract. It must build offline with Cargo
and the Rust standard library. Give failed commands an actionable error.

A topic's partitions are independent logs. Read back exact event bodies in
order from the requested offset, including after a restart. An exact retry
under the same event ID should get the same offset, not create another event.
Reusing that ID for a different body in the same partition is a mistake.

Success means the entry is safe in both places. If the backup is unreachable,
keep the work locally for later but don't show it to readers or call it done.
Bring the replica up to date in order when it comes back. A connection can die
after the other end has accepted a write; retrying must not lose or double it.

Real outages leave torn or damaged bytes at the end of a segment. We need to
check the log and get past damage to unfinished work without losing any of the
confirmed history. Don't quietly call damage to confirmed data a clean log.

We pass a higher generation when replacing a writer. The old process might
only be frozen, or its network request or reply might still be in flight.
Neither can undo the takeover. A slow replica write for one partition must
not stop other partitions from making progress in their own processes.
