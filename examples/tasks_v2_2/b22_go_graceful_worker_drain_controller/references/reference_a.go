package main

import (
	"container/list"
	"context"
	"sync"
)

const (
	phaseRunning      = "RUNNING"
	phaseDraining     = "DRAINING"
	phaseStopped      = "STOPPED"
	phaseForceStopped = "FORCE_STOPPED"
)

type lockedPool struct {
	mu  sync.Mutex
	cfg Config

	phase         string
	now           int64
	drainDeadline int64
	escalating    bool
	graceDeadline int64

	// The admission ledger outlives both the FIFO and the active slots.
	accepted map[string]struct{}
	queue    list.List
	queued   map[string]*list.Element // indexes the FIFO for immediate cancellation

	// A key owns a slot. Its value becomes nil after cancellation is signaled.
	active map[string]context.CancelFunc

	completed int
	failed    int
	canceled  int
	abandoned int
}

func NewPool(cfg Config) Controller {
	return &lockedPool{
		cfg:      cfg,
		phase:    phaseRunning,
		accepted: make(map[string]struct{}),
		queued:   make(map[string]*list.Element),
		active:   make(map[string]context.CancelFunc),
	}
}

// All state transitions, including clock boundaries and cancellation signals,
// are synchronous with Apply. None of the helpers below takes the mutex again.
func (p *lockedPool) Apply(event Event) Reply {
	p.mu.Lock()
	defer p.mu.Unlock()

	switch event.Op {
	case "submit":
		return Reply{Accepted: p.submit(event.ID)}
	case "claim":
		return Reply{Lease: p.claim()}
	case "inspect":
		return Reply{Snapshot: &Snapshot{
			Phase:     p.phase,
			Queued:    p.queue.Len(),
			Active:    len(p.active),
			Completed: p.completed,
			Failed:    p.failed,
			Canceled:  p.canceled,
			Abandoned: p.abandoned,
		}}
	case "report":
		p.report(event.ID, event.Outcome)
	case "cancel":
		p.cancel(event.ID)
	case "drain":
		p.drain(event.At)
	case "force":
		p.force()
	case "clock":
		p.advanceClock(event.At)
	}
	return Reply{}
}

func (p *lockedPool) submit(id string) bool {
	if p.phase != phaseRunning {
		return false
	}
	if _, duplicate := p.accepted[id]; duplicate {
		return false
	}
	if p.queue.Len() >= p.cfg.MaxQueue {
		return false
	}

	p.accepted[id] = struct{}{}
	p.queued[id] = p.queue.PushBack(id)
	return true
}

func (p *lockedPool) claim() *Lease {
	if p.phase != phaseRunning || len(p.active) >= p.cfg.MaxConcurrency {
		return nil
	}
	front := p.queue.Front()
	if front == nil {
		return nil
	}

	id := p.removeQueued(front)
	ctx, cancel := context.WithCancel(context.Background())
	p.active[id] = cancel
	return &Lease{ID: id, Context: ctx}
}

func (p *lockedPool) removeQueued(entry *list.Element) string {
	id := p.queue.Remove(entry).(string)
	delete(p.queued, id)
	return id
}

func (p *lockedPool) report(id, outcome string) {
	if _, active := p.active[id]; !active {
		return
	}

	// A cancellation signal neither settles the job nor dictates its outcome.
	switch outcome {
	case "completed":
		p.completed++
	case "failed":
		p.failed++
	case "canceled":
		p.canceled++
	default:
		return
	}
	p.signalActive(id) // Clean up the context even on an ordinary completion.
	delete(p.active, id)
	p.settleShutdown()
}

func (p *lockedPool) cancel(id string) {
	if entry := p.queued[id]; entry != nil {
		p.removeQueued(entry)
		p.canceled++
		return
	}
	p.signalActive(id)
}

func (p *lockedPool) signalActive(id string) {
	if cancel := p.active[id]; cancel != nil {
		cancel()
		p.active[id] = nil
	}
}

func (p *lockedPool) stopAdmission() {
	p.phase = phaseDraining
	p.canceled += p.queue.Len()
	p.queue.Init()
	clear(p.queued)
}

func (p *lockedPool) drain(deadline int64) {
	if p.phase != phaseRunning {
		return
	}
	if deadline < p.now {
		deadline = p.now
	}
	p.drainDeadline = deadline
	p.stopAdmission()
	p.settleShutdown()
}

func (p *lockedPool) force() {
	switch p.phase {
	case phaseRunning:
		p.stopAdmission()
	case phaseDraining:
		if p.escalating {
			return
		}
	default:
		return
	}
	p.beginEscalation(p.now)
	p.settleShutdown()
}

func (p *lockedPool) advanceClock(at int64) {
	if at < p.now || p.phase == phaseStopped || p.phase == phaseForceStopped {
		return
	}
	p.now = at
	p.settleShutdown()
}

func (p *lockedPool) beginEscalation(start int64) {
	p.escalating = true
	p.graceDeadline = start + p.cfg.Grace
	for id := range p.active {
		p.signalActive(id)
	}
}

func (p *lockedPool) settleShutdown() {
	if p.phase != phaseDraining {
		return
	}
	if !p.escalating {
		if len(p.active) == 0 {
			p.phase = phaseStopped
			return
		}
		if p.now < p.drainDeadline {
			return
		}
		// A late clock event still gives grace measured from the scheduled deadline.
		p.beginEscalation(p.drainDeadline)
	}
	// Once escalation starts, an empty active set does not shorten grace.
	if p.now >= p.graceDeadline {
		p.abandoned += len(p.active)
		clear(p.active)
		p.phase = phaseForceStopped
	}
}
