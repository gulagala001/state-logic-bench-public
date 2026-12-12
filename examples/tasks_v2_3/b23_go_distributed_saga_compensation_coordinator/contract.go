package main

// This port represents a cross-service fulfilment desk. Each call delivers one
// message in reception order. Requests it returns go to independent services;
// more than one fulfilment can have requests outstanding at once.
// The host supplies virtual time, starting at zero, in monotonically increasing
// Clock events. Other events carry no timestamp. No wall-clock I/O is needed.

type Step struct {
	Name  string `json:"name"`  // unique within this ordered itinerary
	Pivot bool   `json:"pivot"` // irreversible; at most one per itinerary
}

type EventKind string

const (
	Submit   EventKind = "submit"   // Workflow, Steps (nonempty); IDs aren't reused
	Cancel   EventKind = "cancel"   // Workflow
	Receipt  EventKind = "receipt"  // Workflow, Ticket, Outcome; service or lookup reply
	Operator EventKind = "operator" // Workflow, Case, Decision
	Clock    EventKind = "clock"    // At
)

type Outcome string

const (
	Applied  Outcome = "applied"  // effect happened
	Absent   Outcome = "absent"   // definitive non-effect; this request cannot apply later
	Rejected Outcome = "rejected" // definitive non-effect, with a non-transient error
	Unknown  Outcome = "unknown"  // status still inconclusive; receipt can also be missing
)

type Decision string

const (
	Retry         Decision = "retry"          // try the escalated work again
	Skip          Decision = "skip"           // waive the outstanding undo; not proof of undo
	ManualResolve Decision = "manual_resolve" // attests external undo, including settling/fencing any outstanding attempt
)

type Event struct {
	Kind     EventKind `json:"kind"`
	Workflow string    `json:"workflow,omitempty"`
	Steps    []Step    `json:"steps,omitempty"`
	At       int64     `json:"at,omitempty"`
	Ticket   string    `json:"ticket,omitempty"`
	Outcome  Outcome   `json:"outcome,omitempty"`
	Case     string    `json:"case,omitempty"`
	Decision Decision  `json:"decision,omitempty"`
}

type EffectKind string

const (
	Execute EffectKind = "execute" // Workflow, Step, fresh Ticket
	Undo    EffectKind = "undo"    // Workflow, Step, fresh Ticket
	Lookup  EffectKind = "lookup"  // Workflow, Step, Ticket of that request; read-only
	Review  EffectKind = "review"  // Workflow, Step, fresh Case for this escalation
	Notice  EffectKind = "notice"  // Workflow, Status for the fulfilment desk
)

type Status string

const (
	Completed      Status = "completed"        // itinerary fulfilled
	Restored       Status = "restored"         // stopped with no remaining effects
	ClosedWithDebt Status = "closed_with_debt" // stopped with explicitly waived undo(s)
	CancelDeclined Status = "cancel_declined"  // cancellation could not be honoured; not a final outcome
	CommittedIssue Status = "committed_issue"  // irreversible commitment remains; fulfilment cannot finish
)

type Effect struct {
	Kind     EffectKind `json:"kind"`
	Workflow string     `json:"workflow"`
	Step     string     `json:"step,omitempty"`
	Ticket   string     `json:"ticket,omitempty"`
	Case     string     `json:"case,omitempty"`
	Status   Status     `json:"status,omitempty"`
}

// Execute and Undo are external side effects, not RPC calls. A repeat of an
// already dispatched ticket may be deduplicated by a service, but a fresh ticket
// can perform a new effect. Tickets and case references are scoped to a workflow.
// A service and a lookup can both report the outcome for one ticket. Definitive
// outcomes are consistent and may be replayed long after newer work has begun.
// Lookup does not create a new service attempt. It may return Unknown even if
// the effect will later become Applied. Review requests address undo only and
// a Desk decision refers to the particular Case shown to that operator.

type Coordinator interface {
	Handle(Event) []Effect
}
