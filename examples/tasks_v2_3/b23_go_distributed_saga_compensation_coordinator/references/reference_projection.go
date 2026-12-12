package main

import (
	"sort"
	"strconv"
)

const (
	projectionLookupDelay  = 20
	projectionRetryDelay   = 8
	projectionLookupBudget = 4
	projectionAbsentBudget = 3
)

// Keep the evidence and the emitted instructions in the same append-only log.
// The view is an incremental fold of that log, not the source of truth. The
// reconciler reads the fold and plans one effect at a time, appending that
// effect before planning again. Neither the fold nor the planner calls a partner.
type projectionObservationKind uint8

const (
	projectionItinerary projectionObservationKind = iota
	projectionWithdrawal
	projectionDispatch
	projectionReceipt
	projectionCheck
	projectionReview
	projectionDecision
	projectionNotice
)

type projectionObservation struct {
	kind      projectionObservationKind
	at        int64
	step      int
	reverse   bool
	itinerary []Step
	ticket    string
	caseToken string
	outcome   Outcome
	decision  Decision
	status    Status
}

type projectionLedger struct {
	workflow     string
	observations []projectionObservation
	view         projectionView
}

func (l *projectionLedger) append(o projectionObservation) {
	l.observations = append(l.observations, o)
	l.view.fold(o)
}

type projectionAttempt struct {
	ticket     string
	definitive Outcome
	settledAt  int64
	lastCheck  int64
	checks     int
}

func (a projectionAttempt) pending() bool {
	return a.ticket != "" && a.definitive == ""
}

type projectionStep struct {
	step            Step
	forward, undo   projectionAttempt
	undoAbsences    int
	caseToken       string
	reviewNeeded    bool
	checkRequested  bool
	retryAuthorized bool
	settlement      Decision // Skip records debt; ManualResolve records an attested reversal.
}

func (s *projectionStep) attempt(reverse bool) *projectionAttempt {
	if reverse {
		return &s.undo
	}
	return &s.forward
}

type projectionView struct {
	steps     []projectionStep
	withdrawn bool
	declined  bool
	terminal  Status
}

func (v *projectionView) fold(o projectionObservation) {
	switch o.kind {
	case projectionItinerary:
		v.steps = make([]projectionStep, len(o.itinerary))
		for i, step := range o.itinerary {
			v.steps[i].step = step
		}
		return
	case projectionWithdrawal:
		v.withdrawn = true
		return
	case projectionNotice:
		if o.status == CancelDeclined {
			v.declined = true
		} else {
			v.terminal = o.status
		}
		return
	}

	s := &v.steps[o.step]
	a := s.attempt(o.reverse)
	switch o.kind {
	case projectionDispatch:
		*a = projectionAttempt{ticket: o.ticket, lastCheck: o.at}
		if o.reverse {
			s.retryAuthorized = false
		}
	case projectionReceipt:
		if o.outcome == Unknown {
			return // Inconclusive evidence cannot settle a ticket or reset its clock.
		}
		a.definitive, a.settledAt = o.outcome, o.at
		if o.reverse {
			if o.outcome == Applied {
				s.caseToken, s.reviewNeeded = "", false
			} else if o.outcome == Absent {
				s.undoAbsences++
			}
		}
	case projectionCheck:
		a.checks++
		a.lastCheck = o.at
		if o.reverse {
			s.checkRequested = false
		}
	case projectionReview:
		s.caseToken, s.reviewNeeded = o.caseToken, true
	case projectionDecision:
		s.caseToken = "" // Each display of a case grants one desk decision.
		switch {
		case o.decision == ManualResolve:
			// Attests both the reversal and fencing/settlement of any live ticket.
			s.settlement, s.reviewNeeded = ManualResolve, false
		case s.undo.pending():
			// Neither Retry nor Skip proves a pending undo cannot still apply.
			// Recheck that attempt and issue a new case, not a new undo.
			s.checkRequested = true
		case o.decision == Skip:
			s.settlement, s.reviewNeeded = Skip, false
		case o.decision == Retry:
			s.retryAuthorized, s.reviewNeeded, s.undoAbsences = true, false, 0
		}
	}
}

// Pending means the remote side could still apply a ticket (or already have
// applied it without replying). Normal forward and reverse work never overtake it.
func (v *projectionView) pending() (step int, reverse bool) {
	for i := range v.steps {
		s := &v.steps[i]
		if s.forward.pending() {
			return i, false
		}
		if s.settlement == "" && s.undo.pending() {
			return i, true
		}
	}
	return -1, false
}

type projectionPlan struct {
	kind    EffectKind
	step    int
	reverse bool
	status  Status
}

func (v *projectionView) plan(now int64) projectionPlan {
	if v.terminal != "" {
		return projectionPlan{}
	}

	// The applied forward prefix determines both the next operation and whether
	// the commitment barrier has been crossed. A dispatch alone crosses nothing.
	head, committed := 0, false
	for head < len(v.steps) && v.steps[head].forward.definitive == Applied {
		committed = committed || v.steps[head].step.Pivot
		head++
	}
	if committed && v.withdrawn && !v.declined {
		return projectionPlan{kind: Notice, status: CancelDeclined}
	}

	if i, reverse := v.pending(); i >= 0 {
		s := &v.steps[i]
		a := s.attempt(reverse)
		due := now-a.lastCheck >= projectionLookupDelay
		if reverse {
			if s.checkRequested {
				return projectionPlan{kind: Lookup, step: i, reverse: true}
			}
			// Give even the last scheduled lookup time to yield evidence before
			// escalating. An open case does not stop further lookups.
			if s.caseToken == "" && (s.reviewNeeded || (due && a.checks >= projectionLookupBudget)) {
				return projectionPlan{kind: Review, step: i, reverse: true}
			}
		}
		if due {
			return projectionPlan{kind: Lookup, step: i, reverse: reverse}
		}
		return projectionPlan{}
	}

	rejected := head < len(v.steps) && v.steps[head].forward.definitive == Rejected
	if !committed && (v.withdrawn || rejected) {
		return v.planReversal(head, now)
	}
	if rejected {
		return projectionPlan{kind: Notice, status: CommittedIssue}
	}
	if head == len(v.steps) {
		return projectionPlan{kind: Notice, status: Completed}
	}
	a := v.steps[head].forward
	if a.ticket == "" || now-a.settledAt >= projectionRetryDelay {
		return projectionPlan{kind: Execute, step: head}
	}
	return projectionPlan{}
}

func (v *projectionView) planReversal(head int, now int64) projectionPlan {
	debt := false
	for i := head - 1; i >= 0; i-- {
		s := &v.steps[i]
		debt = debt || s.settlement == Skip
		if s.settlement != "" || s.undo.definitive == Applied {
			continue
		}
		if s.caseToken != "" {
			return projectionPlan{}
		}
		if s.retryAuthorized {
			return projectionPlan{kind: Undo, step: i, reverse: true}
		}
		if s.reviewNeeded || s.undo.definitive == Rejected || s.undoAbsences >= projectionAbsentBudget {
			return projectionPlan{kind: Review, step: i, reverse: true}
		}
		if s.undo.ticket == "" || now-s.undo.settledAt >= projectionRetryDelay {
			return projectionPlan{kind: Undo, step: i, reverse: true}
		}
		return projectionPlan{}
	}
	if debt {
		return projectionPlan{kind: Notice, status: ClosedWithDebt}
	}
	return projectionPlan{kind: Notice, status: Restored}
}

type projectionCoordinator struct {
	now     int64
	serial  uint64
	ledgers map[string]*projectionLedger
	active  map[string]*projectionLedger
}

func NewCoordinator() Coordinator {
	return &projectionCoordinator{
		ledgers: make(map[string]*projectionLedger),
		active:  make(map[string]*projectionLedger),
	}
}

func (c *projectionCoordinator) token(prefix string) string {
	c.serial++
	return prefix + strconv.FormatUint(c.serial, 10)
}

func (c *projectionCoordinator) reconcile(l *projectionLedger) (effects []Effect) {
	for {
		p := l.view.plan(c.now)
		if p.kind == "" {
			return effects
		}
		e := Effect{Kind: p.kind, Workflow: l.workflow, Status: p.status}
		o := projectionObservation{at: c.now, step: p.step, reverse: p.reverse, status: p.status}
		if p.kind != Notice {
			e.Step = l.view.steps[p.step].step.Name
		}
		switch p.kind {
		case Execute, Undo:
			o.kind, o.ticket = projectionDispatch, c.token("ticket-")
			e.Ticket = o.ticket
		case Lookup:
			o.kind, o.ticket = projectionCheck, l.view.steps[p.step].attempt(p.reverse).ticket
			e.Ticket = o.ticket
		case Review:
			o.kind, o.caseToken = projectionReview, c.token("case-")
			e.Case = o.caseToken
		case Notice:
			o.kind = projectionNotice
		}
		l.append(o)
		effects = append(effects, e)
		if l.view.terminal != "" {
			delete(c.active, l.workflow)
			return effects
		}
	}
}

func (c *projectionCoordinator) Handle(e Event) []Effect {
	if e.Kind == Clock {
		if e.At < c.now {
			return nil
		}
		c.now = e.At
		// Independent workflows have independent work plans. Sort only to make
		// simultaneous timer outputs deterministic.
		ids := make([]string, 0, len(c.active))
		for id := range c.active {
			ids = append(ids, id)
		}
		sort.Strings(ids)
		var effects []Effect
		for _, id := range ids {
			effects = append(effects, c.reconcile(c.active[id])...)
		}
		return effects
	}

	if e.Kind == Submit {
		if c.ledgers[e.Workflow] != nil || len(e.Steps) == 0 {
			return nil
		}
		l := &projectionLedger{workflow: e.Workflow}
		l.append(projectionObservation{
			kind: projectionItinerary, at: c.now, itinerary: append([]Step(nil), e.Steps...),
		})
		c.ledgers[e.Workflow], c.active[e.Workflow] = l, l
		return c.reconcile(l)
	}

	l := c.active[e.Workflow]
	if l == nil {
		return nil
	}
	o := projectionObservation{at: c.now}
	switch e.Kind {
	case Cancel:
		if l.view.withdrawn {
			return nil
		}
		o.kind = projectionWithdrawal
	case Receipt:
		i, reverse := l.view.pending()
		if i < 0 || l.view.steps[i].attempt(reverse).ticket != e.Ticket {
			return nil
		}
		switch e.Outcome {
		case Applied, Absent, Rejected, Unknown:
		default:
			return nil
		}
		o.kind, o.step, o.reverse, o.ticket, o.outcome = projectionReceipt, i, reverse, e.Ticket, e.Outcome
	case Operator:
		switch e.Decision {
		case Retry, Skip, ManualResolve:
		default:
			return nil
		}
		if e.Case == "" {
			return nil
		}
		o.step = -1
		for i := range l.view.steps {
			if l.view.steps[i].caseToken == e.Case {
				o.step = i
				break
			}
		}
		if o.step < 0 {
			return nil
		}
		o.kind, o.reverse, o.caseToken, o.decision = projectionDecision, true, e.Case, e.Decision
	default:
		return nil
	}
	l.append(o)
	return c.reconcile(l)
}
