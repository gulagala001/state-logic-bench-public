package main

import (
	"container/list"
	"context"
)

type drainMessage struct {
	event Event
	reply chan Reply
}

// drainActor uses cooperative mailbox ownership. The owner channel hands out
// the entire mutable state to exactly one Apply caller at a time. A caller can
// send to the mailbox or become the owner; a sender waiting for its response
// can also become the owner, so a queued request never needs a future caller
// to wake it up. Owners work in bounded batches and put the state back even
// after shutdown. There is no background goroutine to stop or leak, including
// if the controller is discarded without ever receiving a shutdown event.
type drainActor struct {
	mailbox chan drainMessage
	owner   chan *drainState
}

func NewPool(cfg Config) Controller {
	a := &drainActor{
		mailbox: make(chan drainMessage, 32),
		owner:   make(chan *drainState, 1),
	}
	a.owner <- &drainState{cfg: cfg, jobs: make(map[string]*list.Element)}
	return a
}

func (a *drainActor) Apply(event Event) Reply {
	msg := drainMessage{event: event, reply: make(chan Reply, 1)}
	select {
	case state := <-a.owner:
		a.runBatch(state)
		reply := state.apply(event)
		a.owner <- state
		return reply
	case a.mailbox <- msg:
	}

	select {
	case reply := <-msg.reply:
		return reply
	case state := <-a.owner:
		a.runBatch(state)
		a.owner <- state
		// Our message was either queued when the batch began or was
		// already answered by an earlier owner.
		return <-msg.reply
	}
}

func (a *drainActor) runBatch(state *drainState) {
	// Only the owner receives from the mailbox. Processing exactly its
	// initial length prevents incoming traffic from extending the batch.
	for n := len(a.mailbox); n > 0; n-- {
		msg := <-a.mailbox
		msg.reply <- state.apply(msg.event)
	}
}

type drainStage uint8

const (
	drainOpen drainStage = iota
	drainQuiet
	drainGrace
	drainStopped
	drainCutOff
)

type drainJob struct {
	id     string
	signal context.CancelFunc // nil for a queued job; active until removed from the live list
}

type drainState struct {
	cfg         Config
	stage       drainStage
	now, nextAt int64 // nextAt is the deadline in drainQuiet, cutoff in drainGrace

	waiting list.List
	live    list.List
	jobs    map[string]*list.Element // nil elements are tombstones for accepted IDs

	completed, failed, canceled, abandoned int
}

func (s *drainState) apply(event Event) Reply {
	if event.Op == "inspect" {
		return Reply{Snapshot: s.snapshot()}
	}
	if s.stage == drainStopped || s.stage == drainCutOff {
		return Reply{}
	}

	switch event.Op {
	case "submit":
		if s.stage != drainOpen || s.waiting.Len() >= s.cfg.MaxQueue {
			break
		}
		if _, seen := s.jobs[event.ID]; !seen {
			s.jobs[event.ID] = s.waiting.PushBack(drainJob{id: event.ID})
			return Reply{Accepted: true}
		}
	case "claim":
		if s.stage == drainOpen && s.waiting.Len() > 0 && s.live.Len() < s.cfg.MaxConcurrency {
			job := s.waiting.Remove(s.waiting.Front()).(drainJob)
			ctx, signal := context.WithCancel(context.Background())
			// Allocate an individual Done channel before a racing cancel;
			// WithCancel otherwise permits a shared, already-closed channel.
			_ = ctx.Done()
			job.signal = signal
			s.jobs[job.id] = s.live.PushBack(job)
			return Reply{Lease: &Lease{ID: job.id, Context: ctx}}
		}
	case "cancel":
		if link := s.jobs[event.ID]; link != nil {
			job := link.Value.(drainJob)
			if job.signal == nil {
				s.cancelWaiting(link)
			} else {
				// A signal is not retirement. In particular it leaves the slot occupied.
				job.signal()
			}
		}
	case "report":
		s.report(event.ID, event.Outcome)
	case "drain":
		if s.stage == drainOpen {
			s.clearWaiting()
			s.stage = drainQuiet
			s.nextAt = max(s.now, event.At)
			s.crossBoundaries()
		}
	case "force":
		if s.stage == drainOpen || s.stage == drainQuiet {
			s.clearWaiting()
			s.startGrace(s.now)
			s.crossBoundaries()
		}
	case "clock":
		if event.At > s.now {
			s.now = event.At
			s.crossBoundaries()
		}
	}
	return Reply{}
}

func (s *drainState) cancelWaiting(link *list.Element) {
	job := s.waiting.Remove(link).(drainJob)
	s.jobs[job.id] = nil
	s.canceled++
}

func (s *drainState) clearWaiting() {
	for front := s.waiting.Front(); front != nil; front = s.waiting.Front() {
		s.cancelWaiting(front)
	}
}

func (s *drainState) report(id, outcome string) {
	link := s.jobs[id]
	if link == nil {
		return
	}
	job := link.Value.(drainJob)
	if job.signal == nil {
		return
	}
	switch outcome {
	case "completed":
		s.completed++
	case "failed":
		s.failed++
	case "canceled":
		s.canceled++
	default:
		return
	}
	job.signal()
	s.live.Remove(link)
	s.jobs[id] = nil
	s.crossBoundaries()
}

func (s *drainState) startGrace(from int64) {
	s.stage = drainGrace
	s.nextAt = from + s.cfg.Grace
	for link := s.live.Front(); link != nil; link = link.Next() {
		link.Value.(drainJob).signal()
	}
}

func (s *drainState) crossBoundaries() {
	if s.stage == drainQuiet {
		if s.live.Len() == 0 {
			s.stage = drainStopped
			s.jobs = nil
			return
		}
		if s.now >= s.nextAt {
			// Anchor grace to the scheduled deadline, not the clock receipt.
			s.startGrace(s.nextAt)
		}
	}
	if s.stage == drainGrace && s.now >= s.nextAt {
		// startGrace has already signaled every live context, and nothing
		// can be newly claimed in grace. Discard the remaining live slots.
		s.abandoned += s.live.Len()
		s.live.Init()
		s.jobs = nil
		s.stage = drainCutOff
	}
}

func (s *drainState) snapshot() *Snapshot {
	phase := "DRAINING"
	switch s.stage {
	case drainOpen:
		phase = "RUNNING"
	case drainStopped:
		phase = "STOPPED"
	case drainCutOff:
		phase = "FORCE_STOPPED"
	}
	return &Snapshot{
		Phase:     phase,
		Queued:    s.waiting.Len(),
		Active:    s.live.Len(),
		Completed: s.completed,
		Failed:    s.failed,
		Canceled:  s.canceled,
		Abandoned: s.abandoned,
	}
}
