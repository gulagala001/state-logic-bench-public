package main

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
)

var (
	errEndpointNotFound = errors.New("unknown endpoint")
	errEventNotFound    = errors.New("unknown event")
	errURLChanged       = errors.New("endpoint URL is immutable")
	errPayloadChanged   = errors.New("event ID already has a different payload")
)

type api struct{ store *store }

func routes(store *store) http.Handler {
	a := api{store: store}
	mux := http.NewServeMux()
	const endpointPath = "/tenants/{tenant}/endpoints/{endpoint}"
	const eventPath = endpointPath + "/events/{id}"
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
	})
	mux.HandleFunc("PUT "+endpointPath, validPath(a.putEndpoint))
	mux.HandleFunc("GET "+endpointPath, validPath(a.getEndpoint))
	mux.HandleFunc("POST "+endpointPath+"/events", validPath(a.enqueue))
	mux.HandleFunc("GET "+eventPath, validPath(a.getEvent, "id"))
	mux.HandleFunc("POST "+eventPath+"/cancel", validPath(a.cancel, "id"))
	return mux
}

func validPath(next http.HandlerFunc, extra ...string) http.HandlerFunc {
	names := append([]string{"tenant", "endpoint"}, extra...)
	return func(w http.ResponseWriter, r *http.Request) {
		for _, name := range names {
			if !validID(r.PathValue(name)) {
				fail(w, http.StatusBadRequest, "invalid "+name)
				return
			}
		}
		next(w, r)
	}
}

func (a api) putEndpoint(w http.ResponseWriter, r *http.Request) {
	var input struct {
		URL  string       `json:"url"`
		Mode endpointMode `json:"mode"`
	}
	if !readJSON(w, r, &input) {
		return
	}
	if _, err := receiverBase(input.URL); err != nil || !input.Mode.valid() {
		fail(w, http.StatusBadRequest, "expected an HTTP(S) URL and an active, paused, or disabled mode")
		return
	}
	tenant, id := r.PathValue("tenant"), r.PathValue("endpoint")
	key := endpointKey(tenant, id)
	var out endpoint
	err := a.store.update(func(s *snapshot) (bool, error) {
		ep, exists := s.Endpoints[key]
		if !exists {
			ep = endpoint{Tenant: tenant, ID: id, URL: input.URL, Circuit: "closed"}
		} else if ep.URL != input.URL {
			return false, errURLChanged
		}
		changed := !exists || ep.Mode != input.Mode
		ep.Mode = input.Mode
		s.Endpoints[key], out = ep, ep
		return changed, nil
	})
	respond(w, out, err)
}

func (a api) getEndpoint(w http.ResponseWriter, r *http.Request) {
	s, err := a.store.read()
	var out endpoint
	if err == nil {
		var found bool
		out, found = s.Endpoints[endpointKey(r.PathValue("tenant"), r.PathValue("endpoint"))]
		if !found {
			err = errEndpointNotFound
		}
	}
	respond(w, out, err)
}

func (a api) enqueue(w http.ResponseWriter, r *http.Request) {
	var input struct {
		ID      string  `json:"id"`
		Payload *string `json:"payload"`
	}
	if !readJSON(w, r, &input) {
		return
	}
	if !validID(input.ID) || input.Payload == nil {
		fail(w, http.StatusBadRequest, "expected a valid event ID and a string payload")
		return
	}
	tenant, ep := r.PathValue("tenant"), r.PathValue("endpoint")
	key := eventKey(tenant, ep, input.ID)
	var out event
	err := a.store.update(func(s *snapshot) (bool, error) {
		if _, found := s.Endpoints[endpointKey(tenant, ep)]; !found {
			return false, errEndpointNotFound
		}
		if prior, found := s.Events[key]; found {
			out = prior
			if prior.Payload != *input.Payload {
				return false, errPayloadChanged
			}
			return false, nil
		}
		out = event{ID: input.ID, Tenant: tenant, Endpoint: ep, Payload: *input.Payload, Status: queued}
		s.Events[key] = out
		return true, nil
	})
	respond(w, out, err)
}

func (a api) getEvent(w http.ResponseWriter, r *http.Request) {
	s, err := a.store.read()
	var out event
	if err == nil {
		var found bool
		out, found = s.Events[eventKey(r.PathValue("tenant"), r.PathValue("endpoint"), r.PathValue("id"))]
		if !found {
			err = errEventNotFound
		}
	}
	respond(w, out, err)
}

func (a api) cancel(w http.ResponseWriter, r *http.Request) {
	key := eventKey(r.PathValue("tenant"), r.PathValue("endpoint"), r.PathValue("id"))
	var out event
	err := a.store.update(func(s *snapshot) (bool, error) {
		ev, found := s.Events[key]
		out = ev
		if !found {
			return false, errEventNotFound
		}
		if ev.terminal() {
			return false, nil
		}
		out.Status = canceled
		s.Events[key] = out
		return true, nil
	})
	respond(w, out, err)
}

func readJSON(w http.ResponseWriter, r *http.Request, data any) bool {
	dec := json.NewDecoder(r.Body)
	if dec.Decode(data) == nil && dec.Decode(new(any)) == io.EOF {
		return true
	}
	fail(w, http.StatusBadRequest, "expected a JSON request body")
	return false
}

func respond(w http.ResponseWriter, data any, err error) {
	switch err {
	case nil:
		writeJSON(w, http.StatusOK, data)
	case errEndpointNotFound, errEventNotFound:
		fail(w, http.StatusNotFound, err.Error())
	case errURLChanged, errPayloadChanged:
		fail(w, http.StatusConflict, err.Error())
	default:
		fail(w, http.StatusInternalServerError, "could not access router state")
	}
}

func fail(w http.ResponseWriter, status int, message string) {
	writeJSON(w, status, map[string]string{"error": message})
}

func writeJSON(w http.ResponseWriter, status int, data any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(data)
}
