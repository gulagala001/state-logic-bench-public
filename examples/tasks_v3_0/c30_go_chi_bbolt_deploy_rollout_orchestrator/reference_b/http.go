package main

import (
	"encoding/json"
	"errors"
	"io"
	"log"
	"net/http"
	"net/url"

	"github.com/go-chi/chi/v5"
)

type api struct {
	journal *journal
	wakeup  func()
}

func (a api) routes() http.Handler {
	r := chi.NewRouter()
	r.Get("/health", func(w http.ResponseWriter, _ *http.Request) {
		reply(w, http.StatusOK, map[string]bool{"ready": true})
	})
	r.Post("/rollouts", a.create)
	r.Get("/rollouts/{id}", withID(a.get))
	r.Post("/rollouts/{id}/health", withID(a.health))
	r.Post("/rollouts/{id}/promote", withID(a.promote))
	r.Post("/rollouts/{id}/abort", withID(a.abort))
	return r
}

func withID(h func(http.ResponseWriter, *http.Request, string)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		id := chi.URLParam(r, "id")
		// chi uses RawPath when present and Path otherwise. Only the former
		// still needs to be unescaped (e.g. for an ID containing a slash).
		if r.URL.RawPath != "" {
			var err error
			id, err = url.PathUnescape(id)
			if err != nil {
				http.Error(w, "invalid rollout ID", http.StatusBadRequest)
				return
			}
		}
		h(w, r, id)
	}
}

func reply(w http.ResponseWriter, code int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(value)
}

func writeError(w http.ResponseWriter, err error) {
	var code int
	switch {
	case errors.Is(err, errNotFound):
		code = http.StatusNotFound
	case errors.Is(err, errReusedID), errors.Is(err, errOwned), errors.Is(err, errNotReady),
		errors.Is(err, errFinished), errors.Is(err, errFinal):
		code = http.StatusConflict
	default:
		log.Printf("journal transaction: %v", err)
		http.Error(w, "rollout journal error", http.StatusInternalServerError)
		return
	}
	http.Error(w, err.Error(), code)
}

func decode(w http.ResponseWriter, r *http.Request, value any) bool {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20))
	if err := dec.Decode(value); err != nil {
		return false
	}
	return dec.Decode(new(any)) == io.EOF
}

func (a api) create(w http.ResponseWriter, r *http.Request) {
	var input request
	if !decode(w, r, &input) || !input.valid() {
		http.Error(w, "invalid rollout", http.StatusBadRequest)
		return
	}
	view, created, err := a.journal.create(input)
	if err != nil {
		writeError(w, err)
		return
	}
	if created {
		a.wakeup()
		reply(w, http.StatusAccepted, view)
		return
	}
	reply(w, http.StatusOK, view)
}

func (a api) get(w http.ResponseWriter, _ *http.Request, id string) {
	view, err := a.journal.get(id)
	if err != nil {
		writeError(w, err)
		return
	}
	reply(w, http.StatusOK, view)
}

func (a api) health(w http.ResponseWriter, r *http.Request, id string) {
	var report struct {
		Healthy *bool `json:"healthy"`
	}
	if !decode(w, r, &report) || report.Healthy == nil {
		http.Error(w, "expected health signal", http.StatusBadRequest)
		return
	}
	view, err := a.journal.health(id, *report.Healthy)
	if err != nil {
		writeError(w, err)
		return
	}
	reply(w, http.StatusOK, view)
}

func (a api) promote(w http.ResponseWriter, _ *http.Request, id string) {
	view, err := a.journal.promote(id)
	if err != nil {
		writeError(w, err)
		return
	}
	a.wakeup()
	reply(w, http.StatusAccepted, view)
}

func (a api) abort(w http.ResponseWriter, _ *http.Request, id string) {
	view, err := a.journal.abort(id)
	if err != nil {
		writeError(w, err)
		return
	}
	if view.Status == aborted {
		reply(w, http.StatusOK, view)
		return
	}
	a.wakeup()
	reply(w, http.StatusAccepted, view)
}
