package main

import (
	"strings"
	"unicode"
	"unicode/utf8"
)

type endpointMode string

const (
	active   endpointMode = "active"
	paused   endpointMode = "paused"
	disabled endpointMode = "disabled"
)

func (m endpointMode) valid() bool { return m == active || m == paused || m == disabled }

type endpoint struct {
	Tenant  string       `json:"tenant"`
	ID      string       `json:"id"`
	URL     string       `json:"url"`
	Mode    endpointMode `json:"mode"`
	Circuit string       `json:"circuit"` // closed, open, or half_open
}

type eventStatus string

const (
	queued     eventStatus = "queued"
	delivering eventStatus = "delivering"
	delivered  eventStatus = "delivered"
	canceled   eventStatus = "canceled"
	dead       eventStatus = "dead"
)

type event struct {
	ID       string      `json:"id"`
	Tenant   string      `json:"tenant"`
	Endpoint string      `json:"endpoint"`
	Payload  string      `json:"payload"`
	Status   eventStatus `json:"status"`
	Receipt  *string     `json:"receipt,omitempty"`
}

func (e event) terminal() bool {
	return e.Status == delivered || e.Status == canceled || e.Status == dead
}

// IDs are case-sensitive single path segments, not path fragments.
func validID(id string) bool {
	return strings.TrimSpace(id) != "" && id != "." && id != ".." &&
		!strings.ContainsAny(id, `/\`) && utf8.ValidString(id) &&
		strings.IndexFunc(id, unicode.IsControl) < 0
}

func endpointKey(tenant, id string) string        { return tenant + "/" + id }
func eventKey(tenant, endpoint, id string) string { return endpointKey(tenant, endpoint) + "/" + id }
