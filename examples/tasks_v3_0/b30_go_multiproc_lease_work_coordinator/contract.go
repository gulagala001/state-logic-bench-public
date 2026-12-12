package main

import "time"

// The incident ledger has one fence register per job (initially zero). SetFence
// replaces it atomically; zero denies all writes. A worker's output is appended
// if its positive epoch matches the register at DELIVERY, not when it was sent.
// There is no per-job uniqueness constraint. Committed returns the epoch of the
// most recent append, or zero. Methods on these ports are safe for concurrent use.
type World interface {
	SetFence(job string, epoch uint64)
	Committed(job string) uint64
	Start(job string, epoch uint64) Worker
	SilenceLimit() time.Duration // how long a healthy worker may go without a heartbeat
}

// Start launches a process for one attempt. It sends heartbeats and at most one
// output; even after exit, an output already in transit can still arrive. Stop
// terminates and reaps the process before returning, including a frozen one.
type Worker interface {
	LastBeat() time.Time   // initially the launch time
	Done() <-chan struct{} // closed after the process is reaped
	Stop()
}

type State string

const (
	Unknown   State = "unknown"
	Active    State = "active"
	Completed State = "completed"
	Canceled  State = "canceled"
)

// Desk calls can overlap. Cancel reports whether it stopped an active job.
// State must reflect the outcome once settled. Close is called after client
// calls return and must leave no live workers or write authority behind.
type Coordinator interface {
	Submit(job string)
	Cancel(job string) bool
	State(job string) State
	Close()
}
