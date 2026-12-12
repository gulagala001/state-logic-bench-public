package main

import (
	"errors"
	"slices"
)

const (
	pending   = "pending"
	active    = "active"
	aborting  = "aborting"
	completed = "completed"
	aborted   = "aborted"
)

var (
	errNotFound = errors.New("rollout not found")
	errReusedID = errors.New("rollout ID already used for a different request")
	errOwned    = errors.New("another rollout owns this service")
	errNotReady = errors.New("rollout has no confirmed stage ready for this action")
	errFinished = errors.New("rollout already completed")
	errFinal    = errors.New("final apply may have committed; abort is unsafe until it is reconciled")
)

type request struct {
	ID      string `json:"rollout_id"`
	Service string `json:"service"`
	Target  string `json:"target_version"`
	Stages  []int  `json:"stages"`
}

func (r request) valid() bool {
	if r.ID == "" || r.Service == "" || r.Target == "" {
		return false
	}
	last := 0
	for _, p := range r.Stages {
		if p <= last || p > 100 {
			return false
		}
		last = p
	}
	return last == 100
}

func (r request) same(other request) bool {
	return r.ID == other.ID && r.Service == other.Service && r.Target == other.Target && slices.Equal(r.Stages, other.Stages)
}

type rolloutView struct {
	request
	Status  string `json:"status"`
	Percent int    `json:"percent"`
}

type rollout struct {
	rolloutView
	Baseline  string        `json:"baseline"`
	Anchor    *clusterState `json:"anchor"` // last confirmed state, or the state before the first apply
	High      int64         `json:"high_revision"`
	HealthyAt int64         `json:"healthy_at_revision"`
	Pending   uint64        `json:"pending_intent"`
	Uncertain bool          `json:"dispatch_may_have_committed"`
}

type intent struct {
	RolloutID  string `json:"rollout_id"`
	Service    string `json:"service"`
	Percent    int    `json:"percent"`
	Supersedes uint64 `json:"supersedes,omitempty"`
}

type clusterState struct {
	Service  string `json:"service"`
	ID       string `json:"rollout_id"`
	Stable   string `json:"stable_version"`
	Target   string `json:"target_version"`
	Percent  int    `json:"percent"`
	Revision int64  `json:"revision"`
	Key      string `json:"idempotency_key"`
}
