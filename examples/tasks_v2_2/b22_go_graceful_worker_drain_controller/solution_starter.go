package main

import (
	"context"
	"sync"
)

// This prototype can submit and run jobs, but its admission, cancellation,
// and shutdown behavior are not a production policy.
type prototypePool struct {
	mu       sync.RWMutex
	config   Config
	queue    []string
	seen     map[string]struct{}
	active   map[string]prototypeJob
	inUse    int
	now      int64
	deadline int64
	totals   Snapshot
}

type prototypeJob struct {
	ctx    context.Context
	cancel context.CancelFunc
}

func NewPool(cfg Config) Controller {
	return &prototypePool{
		config: cfg,
		seen:   make(map[string]struct{}),
		active: make(map[string]prototypeJob),
		totals: Snapshot{Phase: "RUNNING"},
	}
}

func (p *prototypePool) Apply(e Event) Reply {
	switch e.Op {
	case "submit":
		return Reply{Accepted: p.submit(e.ID)}
	case "inspect":
		p.mu.RLock()
		s := p.totals
		s.Queued, s.Active = len(p.queue), len(p.active)
		p.mu.RUnlock()
		return Reply{Snapshot: &s}
	}

	p.mu.Lock()
	defer p.mu.Unlock()

	switch e.Op {
	case "claim":
		if p.totals.Phase == "RUNNING" && len(p.queue) > 0 && p.inUse < p.config.MaxConcurrency {
			id := p.queue[0]
			p.queue[0] = ""
			p.queue = p.queue[1:]
			ctx, cancel := context.WithCancel(context.Background())
			p.active[id] = prototypeJob{ctx: ctx, cancel: cancel}
			p.inUse++
			return Reply{Lease: &Lease{ID: id, Context: ctx}}
		}
	case "cancel":
		p.cancel(e.ID)
	case "report":
		if _, ok := p.active[e.ID]; ok || p.terminal() {
			p.report(e)
			p.checkDrain()
		}
	case "drain":
		if p.totals.Phase == "RUNNING" {
			p.totals.Phase = "DRAINING"
			p.deadline = e.At
			p.dropQueue()
			p.checkDrain()
		}
	case "force":
		if !p.terminal() {
			p.stopNow()
		}
	case "clock":
		if e.At > p.now {
			p.now = e.At
		}
		p.checkDrain()
	}
	return Reply{}
}

func (p *prototypePool) submit(id string) bool {
	p.mu.RLock()
	_, seen := p.seen[id]
	allowed := !p.terminal() && !seen && len(p.queue) < p.config.MaxQueue
	p.mu.RUnlock()
	if !allowed {
		return false
	}

	p.mu.Lock()
	defer p.mu.Unlock()
	p.seen[id] = struct{}{}
	p.queue = append(p.queue, id)
	return true
}

func (p *prototypePool) cancel(id string) {
	if job, ok := p.active[id]; ok {
		job.cancel()
		return
	}
	for i, queued := range p.queue {
		if queued == id {
			copy(p.queue[i:], p.queue[i+1:])
			p.queue[len(p.queue)-1] = ""
			p.queue = p.queue[:len(p.queue)-1]
			p.totals.Canceled++
			return
		}
	}
}

func (p *prototypePool) report(e Event) {
	switch e.Outcome {
	case "completed":
		p.totals.Completed++
	case "failed":
		p.totals.Failed++
	case "canceled":
		p.totals.Canceled++
	}
	if job, ok := p.active[e.ID]; ok {
		if job.ctx.Err() == nil {
			p.inUse--
		}
		job.cancel()
		delete(p.active, e.ID)
	}
}

func (p *prototypePool) terminal() bool {
	return p.totals.Phase == "STOPPED" || p.totals.Phase == "FORCE_STOPPED"
}

func (p *prototypePool) dropQueue() {
	p.totals.Canceled += len(p.queue)
	p.queue = nil
}

func (p *prototypePool) checkDrain() {
	if p.totals.Phase != "DRAINING" {
		return
	}
	if len(p.active) == 0 {
		p.dropQueue()
		p.totals.Phase = "STOPPED"
	} else if p.now >= p.deadline {
		p.stopNow()
	}
}

func (p *prototypePool) stopNow() {
	p.dropQueue()
	for id, job := range p.active {
		job.cancel()
		delete(p.active, id)
		p.totals.Abandoned++
	}
	p.inUse = 0
	p.totals.Phase = "FORCE_STOPPED"
}
