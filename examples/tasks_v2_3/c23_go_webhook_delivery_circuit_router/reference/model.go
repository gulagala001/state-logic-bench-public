package main

import (
	"strings"
	"unicode"
	"unicode/utf8"
)

type Endpoint struct {
	Tenant  string `json:"tenant"`
	ID      string `json:"id"`
	URL     string `json:"url"`
	Mode    string `json:"mode"`
	Circuit string `json:"circuit"`
}

type Event struct {
	ID       string  `json:"id"`
	Tenant   string  `json:"tenant"`
	Endpoint string  `json:"endpoint"`
	Payload  string  `json:"payload"`
	Status   string  `json:"status"`
	Receipt  *string `json:"receipt,omitempty"`
}

const (
	active   = "active"
	paused   = "paused"
	disabled = "disabled"

	closed   = "closed"
	open     = "open"
	halfOpen = "half_open"

	queued     = "queued"
	delivering = "delivering"
	delivered  = "delivered"
	canceled   = "canceled"
	dead       = "dead"
)

// IDs are single path segments, not filesystem names. Escaping remains necessary
// even for accepted IDs (e.g. a literal percent sign or non-ASCII characters).
func validID(s string) bool {
	return strings.TrimSpace(s) != "" && s != "." && s != ".." && utf8.ValidString(s) &&
		!strings.ContainsAny(s, `/\`) && strings.IndexFunc(s, unicode.IsControl) < 0
}

func (e Event) terminal() bool {
	return e.Status == delivered || e.Status == canceled || e.Status == dead
}

const schemaVersion = 1

type state struct {
	Version   int                                  `json:"version"`
	Serial    uint64                               `json:"serial"`
	Endpoints map[string]map[string]*endpointState `json:"endpoints"`
}

func (s *state) nextSerial() uint64 {
	s.Serial++
	return s.Serial
}

func (s *state) endpoint(tenant, id string) *endpointState {
	return s.Endpoints[tenant][id]
}

type endpointState struct {
	Endpoint
	Failures  int                     `json:"failures,omitempty"`
	OpenUntil int64                   `json:"open_until,omitempty"`
	Claim     *lease                  `json:"claim,omitempty"`
	Events    map[string]*storedEvent `json:"events"`
}

type storedEvent struct {
	Event
	Order           uint64 `json:"order"`
	RetryAt         int64  `json:"retry_at,omitempty"`
	PendingUntil    int64  `json:"pending_until,omitempty"`
	CancelRequested bool   `json:"cancel_requested,omitempty"`
}

type lease struct {
	EventID string `json:"event_id"`
	Token   uint64 `json:"token"`
	Until   int64  `json:"until"`
}

func (ep *endpointState) finish(e *storedEvent, status string, receipt *string) {
	e.Status, e.Receipt = status, receipt
	e.PendingUntil, e.RetryAt, e.CancelRequested = 0, 0, false
	ep.release(e)
}

func (ep *endpointState) release(e *storedEvent) {
	if e.Status == delivering {
		e.Status = queued
	}
	if ep.Claim != nil && ep.Claim.EventID == e.ID {
		ep.Claim = nil
	}
}
