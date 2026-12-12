package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"strings"
)

type api struct{ storage *store }

type httpError struct {
	code    int
	message string
}

func (e httpError) Error() string { return e.message }

var endpointNotFound = httpError{http.StatusNotFound, "endpoint not found"}
var eventNotFound = httpError{http.StatusNotFound, "event not found"}

func (a api) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.URL.EscapedPath() == "/health" {
		if r.Method != http.MethodGet {
			allow(w, http.MethodGet)
			return
		}
		writeJSON(w, http.StatusOK, struct {
			OK bool `json:"ok"`
		}{true})
		return
	}
	// Split before unescaping; reject escaped slashes instead of letting them
	// alter the route or alias another endpoint. Do not auto-clean dot segments.
	parts := strings.Split(strings.TrimPrefix(r.URL.EscapedPath(), "/"), "/")
	if len(parts) < 4 || parts[0] != "tenants" || parts[2] != "endpoints" {
		writeError(w, http.StatusNotFound, "route not found")
		return
	}
	tenant, tenantOK := pathID(parts[1])
	endpoint, endpointOK := pathID(parts[3])
	if !tenantOK || !endpointOK {
		writeError(w, http.StatusBadRequest, "invalid tenant or endpoint ID")
		return
	}
	if len(parts) == 4 {
		switch r.Method {
		case http.MethodGet:
			a.getEndpoint(w, r, tenant, endpoint)
		case http.MethodPut:
			a.putEndpoint(w, r, tenant, endpoint)
		default:
			allow(w, http.MethodGet, http.MethodPut)
		}
		return
	}
	if parts[4] == "events" && len(parts) <= 7 {
		if len(parts) == 5 {
			if r.Method != http.MethodPost {
				allow(w, http.MethodPost)
				return
			}
			a.enqueue(w, r, tenant, endpoint)
			return
		}
		id, ok := pathID(parts[5])
		if !ok {
			writeError(w, http.StatusBadRequest, "invalid event ID")
			return
		}
		if len(parts) == 6 {
			if r.Method != http.MethodGet {
				allow(w, http.MethodGet)
				return
			}
			a.getEvent(w, r, tenant, endpoint, id)
			return
		}
		if parts[6] == "cancel" {
			if r.Method != http.MethodPost {
				allow(w, http.MethodPost)
				return
			}
			a.cancel(w, r, tenant, endpoint, id)
			return
		}
	}
	writeError(w, http.StatusNotFound, "route not found")
}

func pathID(segment string) (string, bool) {
	id, err := url.PathUnescape(segment)
	return id, err == nil && validID(id)
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func writeError(w http.ResponseWriter, code int, msg string) {
	writeJSON(w, code, struct {
		Message string `json:"error"`
	}{msg})
}

func allow(w http.ResponseWriter, methods ...string) {
	w.Header().Set("Allow", strings.Join(methods, ", "))
	writeError(w, http.StatusMethodNotAllowed, "method not allowed")
}

func respond(w http.ResponseWriter, code int, v any, err error) {
	if err == nil {
		writeJSON(w, code, v)
		return
	}
	var e httpError
	if errors.As(err, &e) {
		writeError(w, e.code, e.message)
		return
	}
	log.Printf("admin storage operation: %v", err)
	writeError(w, http.StatusServiceUnavailable, "state temporarily unavailable")
}

func decodeBody(w http.ResponseWriter, r *http.Request, v any) bool {
	d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4<<20))
	d.DisallowUnknownFields()
	err := d.Decode(v)
	if err == nil {
		if err = d.Decode(new(any)); err == io.EOF {
			return true
		} else if err == nil {
			err = fmt.Errorf("expected one JSON value")
		}
	}
	var tooLarge *http.MaxBytesError
	if errors.As(err, &tooLarge) {
		writeError(w, http.StatusRequestEntityTooLarge, "request body too large")
	} else {
		writeError(w, http.StatusBadRequest, "invalid JSON body")
	}
	return false
}

func (a api) getEndpoint(w http.ResponseWriter, r *http.Request, tenant, id string) {
	var out Endpoint
	err := a.storage.view(r.Context(), func(st *state) error {
		ep := st.endpoint(tenant, id)
		if ep == nil {
			return endpointNotFound
		}
		out = ep.Endpoint
		return nil
	})
	respond(w, http.StatusOK, out, err)
}

func (a api) putEndpoint(w http.ResponseWriter, r *http.Request, tenant, id string) {
	var in struct {
		URL  string `json:"url"`
		Mode string `json:"mode"`
	}
	if !decodeBody(w, r, &in) {
		return
	}
	if _, err := parseBase(in.URL); err != nil {
		writeError(w, http.StatusBadRequest, err.Error())
		return
	}
	if in.Mode != active && in.Mode != paused && in.Mode != disabled {
		writeError(w, http.StatusBadRequest, "invalid endpoint mode")
		return
	}
	var out Endpoint
	code := http.StatusOK
	err := a.storage.update(r.Context(), func(st *state) (bool, error) {
		if ep := st.endpoint(tenant, id); ep != nil {
			if ep.URL != in.URL {
				return false, httpError{http.StatusConflict, "endpoint URL is immutable"}
			}
			changed := ep.Mode != in.Mode
			ep.Mode = in.Mode
			out = ep.Endpoint
			return changed, nil
		}
		out = Endpoint{Tenant: tenant, ID: id, URL: in.URL, Mode: in.Mode, Circuit: closed}
		if st.Endpoints[tenant] == nil {
			st.Endpoints[tenant] = make(map[string]*endpointState)
		}
		st.Endpoints[tenant][id] = &endpointState{Endpoint: out, Events: make(map[string]*storedEvent)}
		code = http.StatusCreated
		return true, nil
	})
	respond(w, code, out, err)
}

func (a api) enqueue(w http.ResponseWriter, r *http.Request, tenant, endpoint string) {
	var in struct {
		ID      string  `json:"id"`
		Payload *string `json:"payload"`
	}
	if !decodeBody(w, r, &in) {
		return
	}
	if !validID(in.ID) || in.Payload == nil {
		writeError(w, http.StatusBadRequest, "valid event ID and string payload required")
		return
	}
	var out Event
	code := http.StatusOK
	err := a.storage.update(r.Context(), func(st *state) (bool, error) {
		ep := st.endpoint(tenant, endpoint)
		if ep == nil {
			return false, endpointNotFound
		}
		if e := ep.Events[in.ID]; e != nil {
			if e.Payload != *in.Payload {
				return false, httpError{http.StatusConflict, "event ID already used with another payload"}
			}
			out = e.Event
			return false, nil
		}
		out = Event{Tenant: tenant, Endpoint: endpoint, ID: in.ID, Payload: *in.Payload, Status: queued}
		ep.Events[in.ID] = &storedEvent{Event: out, Order: st.nextSerial()}
		code = http.StatusAccepted
		return true, nil
	})
	respond(w, code, out, err)
}

func (a api) getEvent(w http.ResponseWriter, r *http.Request, tenant, endpoint, id string) {
	var out Event
	err := a.storage.view(r.Context(), func(st *state) error {
		ep := st.endpoint(tenant, endpoint)
		if ep == nil {
			return endpointNotFound
		}
		e := ep.Events[id]
		if e == nil {
			return eventNotFound
		}
		out = e.Event
		return nil
	})
	respond(w, http.StatusOK, out, err)
}

func (a api) cancel(w http.ResponseWriter, r *http.Request, tenant, endpoint, id string) {
	var out Event
	code := http.StatusOK
	err := a.storage.update(r.Context(), func(st *state) (bool, error) {
		ep := st.endpoint(tenant, endpoint)
		if ep == nil {
			return false, endpointNotFound
		}
		e := ep.Events[id]
		if e == nil {
			return false, eventNotFound
		}
		if e.terminal() {
			out = e.Event
			return false, nil
		}
		if e.PendingUntil != 0 {
			// A POST that was authorized may still commit, even if its HTTP
			// call timed out. Record intent, stop new sends, and let a worker
			// determine the terminal result without blocking the admin API.
			changed := !e.CancelRequested
			e.CancelRequested = true
			out = e.Event
			code = http.StatusAccepted
			return changed, nil
		}
		if ep.Claim != nil && ep.Claim.EventID == e.ID {
			ep.abandonProbe()
		}
		ep.finish(e, canceled, nil)
		out = e.Event
		return true, nil
	})
	respond(w, code, out, err)
}
