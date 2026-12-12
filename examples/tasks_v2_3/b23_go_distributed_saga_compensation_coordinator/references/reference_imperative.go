package main

import (
	"container/list"
	"strconv"
)

type sagaPhase uint8

const (
	forwardReady sagaPhase = iota
	forwardAwait
	forwardDelay
	undoReady
	undoAwait
	undoDelay
	undoKnownReview
	undoUncertainReview
	committedFailure
)

const (
	sagaLookupDelay  = 20
	sagaRetryDelay   = 8
	sagaUndoAttempts = 3
	sagaUndoLookups  = 4
)

// An attempt survives silence and Unknown. Only a definitive receipt or a
// desk attestation can retire it; a timer may query it, never replace it.
type sagaAttempt struct {
	ticket   string
	step     int
	lookupAt uint64
	lookups  int
}

type sagaWorkflow struct {
	id              string
	steps           []Step
	phase           sagaPhase
	next            int
	reversible      []int // stack of confirmed reversible forward effects
	committed       bool
	cancelRequested bool
	declineSent     bool
	debt            bool

	attempt      sagaAttempt
	retryAt      uint64
	undoFailures int // failures for the current top of the stack
	caseID       string
	active       *list.Element
}

type sagaCoordinator struct {
	now       uint64
	serial    uint64
	workflows map[string]*sagaWorkflow // nil entry is a terminal tombstone
	active    list.List                // stable visitation order for clock events
}

func NewCoordinator() Coordinator {
	return &sagaCoordinator{workflows: make(map[string]*sagaWorkflow)}
}

func (c *sagaCoordinator) Handle(e Event) []Effect {
	var out []Effect
	if e.Kind == Clock {
		if e.At < 0 || uint64(e.At) < c.now {
			return nil
		}
		c.now = uint64(e.At)
		for el := c.active.Front(); el != nil; {
			next := el.Next()
			sagaTurn{c, el.Value.(*sagaWorkflow), &out}.advance()
			el = next
		}
		return out
	}

	w, exists := c.workflows[e.Workflow]
	if e.Kind == Submit {
		if exists || len(e.Steps) == 0 {
			return nil
		}
		w = &sagaWorkflow{id: e.Workflow, steps: append([]Step(nil), e.Steps...), phase: forwardReady}
		c.workflows[w.id] = w
		w.active = c.active.PushBack(w)
	}
	if w == nil {
		return nil
	}

	turn := sagaTurn{c, w, &out}
	switch e.Kind {
	case Cancel:
		turn.cancel()
	case Receipt:
		turn.receipt(e)
	case Operator:
		turn.operator(e)
	}
	turn.advance()
	return out
}

// A turn changes one booking and only produces messages. It never waits for a
// service or the desk, so a blocked booking cannot hold up another booking.
type sagaTurn struct {
	coordinator *sagaCoordinator
	workflow    *sagaWorkflow
	out         *[]Effect
}

func (t sagaTurn) emit(e Effect) {
	e.Workflow = t.workflow.id
	*t.out = append(*t.out, e)
}

func (t sagaTurn) token(prefix string) string {
	t.coordinator.serial++
	return prefix + strconv.FormatUint(t.coordinator.serial, 10)
}

func (t sagaTurn) dispatch(kind EffectKind, index int, phase sagaPhase) {
	w := t.workflow
	w.phase = phase
	w.attempt = sagaAttempt{
		ticket:   t.token("ticket-"),
		step:     index,
		lookupAt: t.coordinator.now + sagaLookupDelay,
	}
	t.emit(Effect{Kind: kind, Step: w.steps[index].Name, Ticket: w.attempt.ticket})
}

func (t sagaTurn) lookup() {
	w := t.workflow
	a := &w.attempt
	a.lookups++
	a.lookupAt = t.coordinator.now + sagaLookupDelay
	t.emit(Effect{Kind: Lookup, Step: w.steps[a.step].Name, Ticket: a.ticket})
}

func (w *sagaWorkflow) undoIndex() int {
	return w.reversible[len(w.reversible)-1]
}

func (t sagaTurn) advance() {
	w := t.workflow
	now := t.coordinator.now

	// Only the dispatchable forward phases can be stopped here. A pending
	// request must first settle, even when the request is the pivot itself.
	if (w.phase == forwardReady || w.phase == forwardDelay) && w.cancelRequested && !w.committed {
		w.phase = undoReady
	}
	switch w.phase {
	case forwardDelay:
		if now < w.retryAt {
			return
		}
		fallthrough
	case forwardReady:
		if w.next == len(w.steps) {
			t.finish(Completed)
			return
		}
		t.dispatch(Execute, w.next, forwardAwait)
	case undoDelay:
		if now < w.retryAt {
			return
		}
		fallthrough
	case undoReady:
		if len(w.reversible) == 0 {
			if w.debt {
				t.finish(ClosedWithDebt)
			} else {
				t.finish(Restored)
			}
			return
		}
		t.dispatch(Undo, w.undoIndex(), undoAwait)
	case committedFailure:
		t.finish(CommittedIssue)
	case forwardAwait, undoAwait, undoUncertainReview:
		if now < w.attempt.lookupAt {
			return
		}
		if w.phase == undoAwait && w.attempt.lookups >= sagaUndoLookups {
			t.review(undoUncertainReview)
		}
		t.lookup()
	}
}

func (t sagaTurn) cancel() {
	w := t.workflow
	w.cancelRequested = true
	if w.committed {
		t.declineCancel()
	}
}

func (t sagaTurn) declineCancel() {
	w := t.workflow
	if !w.declineSent {
		w.declineSent = true
		t.emit(Effect{Kind: Notice, Status: CancelDeclined})
	}
}

func (t sagaTurn) receipt(e Event) {
	w := t.workflow
	if w.attempt.ticket == "" || e.Ticket != w.attempt.ticket {
		return
	}
	switch e.Outcome {
	case Applied, Absent, Rejected:
		// Both service and lookup receipts can settle the same attempt.
	default:
		// Inconclusive replies don't delay the next scheduled lookup.
		return
	}
	index := w.attempt.step
	w.attempt = sagaAttempt{}
	w.caseID = ""
	if w.phase == forwardAwait {
		t.settleForward(index, e.Outcome)
	} else {
		t.settleUndo(e.Outcome)
	}
}

func (t sagaTurn) settleForward(index int, outcome Outcome) {
	w := t.workflow
	switch outcome {
	case Applied:
		if w.steps[index].Pivot {
			w.committed = true
			if w.cancelRequested {
				t.declineCancel()
			}
		} else if !w.committed {
			w.reversible = append(w.reversible, index)
		}
		w.next++
		w.phase = forwardReady
	case Absent:
		w.phase = forwardDelay
		w.retryAt = t.coordinator.now + sagaRetryDelay
	case Rejected:
		if w.committed {
			// Keep terminal processing in advance, like all other outcomes.
			w.phase = committedFailure
		} else {
			w.phase = undoReady
		}
	}
}

func (t sagaTurn) settleUndo(outcome Outcome) {
	w := t.workflow
	if outcome == Applied {
		t.dropUndo(false)
		return
	}
	w.undoFailures++
	if outcome == Absent && w.undoFailures < sagaUndoAttempts {
		w.phase = undoDelay
		w.retryAt = t.coordinator.now + sagaRetryDelay
		return
	}
	t.review(undoKnownReview)
}

func (t sagaTurn) review(phase sagaPhase) {
	w := t.workflow
	w.phase = phase
	w.caseID = t.token("case-")
	t.emit(Effect{Kind: Review, Step: w.steps[w.undoIndex()].Name, Case: w.caseID})
}

func (t sagaTurn) operator(e Event) {
	w := t.workflow
	if w.caseID == "" || e.Case != w.caseID {
		return
	}
	switch e.Decision {
	case ManualResolve:
		t.dropUndo(false)
	case Retry, Skip:
		if w.phase == undoUncertainReview {
			// Neither choice settles an ambiguous undo. Check its ticket and
			// renew the case so this authorization cannot be replayed.
			t.lookup()
			t.review(undoUncertainReview)
		} else if e.Decision == Skip {
			t.dropUndo(true)
		} else {
			w.caseID = ""
			w.undoFailures = 0
			w.phase = undoReady
		}
	}
}

func (t sagaTurn) dropUndo(waived bool) {
	w := t.workflow
	w.reversible = w.reversible[:len(w.reversible)-1]
	w.debt = w.debt || waived
	w.attempt = sagaAttempt{}
	w.caseID = ""
	w.undoFailures = 0
	w.phase = undoReady
}

func (t sagaTurn) finish(status Status) {
	w := t.workflow
	t.coordinator.workflows[w.id] = nil
	t.coordinator.active.Remove(w.active)
	t.emit(Effect{Kind: Notice, Status: status})
}
