package main

import "context"

type Config struct {
	MaxConcurrency int   `json:"max_concurrency"`
	MaxQueue       int   `json:"max_queue"`
	Grace          int64 `json:"grace"`
}

type Event struct {
	Op      string `json:"op"`
	ID      string `json:"id"`
	Outcome string `json:"outcome"`
	At      int64  `json:"at"`
}

type Lease struct {
	ID      string
	Context context.Context
}

type Snapshot struct {
	Phase     string `json:"phase"`
	Queued    int    `json:"queued"`
	Active    int    `json:"active"`
	Completed int    `json:"completed"`
	Failed    int    `json:"failed"`
	Canceled  int    `json:"canceled"`
	Abandoned int    `json:"abandoned"`
}

type Reply struct {
	Accepted bool
	Lease    *Lease
	Snapshot *Snapshot
}

type Controller interface {
	Apply(Event) Reply
}
