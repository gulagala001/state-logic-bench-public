# Keep a replicated control-plane registry dependable through a cluster resize
Implement the Go node behind a registry that operators read and write while machines are added, removed, or replaced.
Changing the roster must not let two sides of a split both confirm conflicting changes to the registry.
A successful read must reflect writes that had already succeeded when the read began, even if it reaches yesterday’s leader.
A machine cut off from the cluster’s voting majority must not confirm new writes or serve stale reads as current.
A healthy voting majority must keep serving overlapping requests, and a resize must finish when the required machines can communicate despite a minority failure.
New and badly lagging machines have to catch up without keeping or shipping an indefinitely growing history, or interrupting normal writes.
Recovering an older copy must never erase a confirmed change or roll a machine’s applied state back.
Links can fail in only one direction; packets can be lost, delayed, reordered, or delivered again long after they were sent.
A machine can crash and return with only what it saved locally. Once communication is restored, the cluster must settle on the latest committed state.
Use `contract.go` and implement the node in `solution.go` with the Go standard library. Each machine has its own instance; the host supplies client calls, virtual time, packets, and local durable storage.
