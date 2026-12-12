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

func (o *orchestrator) routes() http.Handler {
	r := chi.NewRouter()
	r.Get("/health", func(w http.ResponseWriter, _ *http.Request) {
		reply(w, http.StatusOK, map[string]bool{"ready": true})
	})
	r.Post("/rollouts", o.create)
	r.Get("/rollouts/{id}", o.get)
	r.Post("/rollouts/{id}/health", o.reportHealth)
	r.Post("/rollouts/{id}/promote", o.promote)
	r.Post("/rollouts/{id}/abort", o.abort)
	return r
}

func reply(w http.ResponseWriter, code int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(body)
}

func replyError(w http.ResponseWriter, code int, message string) {
	reply(w, code, map[string]string{"error": message})
}

func replyFailure(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, errNotFound):
		replyError(w, http.StatusNotFound, err.Error())
	case errors.Is(err, errReuse), errors.Is(err, errServiceOwned), errors.Is(err, errHealthStage),
		errors.Is(err, errNoPromotion), errors.Is(err, errCompleted), errors.Is(err, errFinalUnknown):
		replyError(w, http.StatusConflict, err.Error())
	default:
		log.Printf("rollout request: %v", err)
		replyError(w, http.StatusServiceUnavailable, "rollout state temporarily unavailable")
	}
}

func decodeBody(w http.ResponseWriter, r *http.Request, value any) bool {
	d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20))
	return d.Decode(value) == nil && d.Decode(new(any)) == io.EOF
}

func rolloutID(req *http.Request) string {
	id := chi.URLParam(req, "id")
	// chi uses RawPath when it is present and the decoded Path otherwise.
	if req.URL.RawPath != "" {
		id, _ = url.PathUnescape(id)
	}
	return id
}

func (o *orchestrator) create(w http.ResponseWriter, req *http.Request) {
	var spec rolloutRequest
	if !decodeBody(w, req, &spec) || !spec.valid() {
		replyError(w, http.StatusBadRequest, "expected a rollout_id, service, target_version and increasing stages ending at 100")
		return
	}
	lock := o.serviceLock(spec.Service)
	lock.Lock()
	defer lock.Unlock()
	r, created, err := o.store.reserve(spec)
	if err != nil {
		replyFailure(w, err)
		return
	}
	code := http.StatusOK
	if created {
		code = http.StatusCreated
	}
	o.advanceAndReply(w, req, &r, code)
}

func (o *orchestrator) get(w http.ResponseWriter, req *http.Request) {
	r, err := o.store.get(rolloutID(req))
	if err != nil {
		replyFailure(w, err)
		return
	}
	reply(w, http.StatusOK, r.rolloutView)
}

func (o *orchestrator) reportHealth(w http.ResponseWriter, req *http.Request) {
	var input struct {
		Healthy *bool `json:"healthy"`
	}
	if !decodeBody(w, req, &input) || input.Healthy == nil {
		replyError(w, http.StatusBadRequest, "expected healthy boolean")
		return
	}
	r, err := o.health(rolloutID(req), *input.Healthy)
	if err != nil {
		replyFailure(w, err)
		return
	}
	reply(w, http.StatusOK, r.rolloutView)
}

func (o *orchestrator) promote(w http.ResponseWriter, req *http.Request) {
	snapshot, err := o.store.get(rolloutID(req))
	if err != nil {
		replyFailure(w, err)
		return
	}
	if snapshot.Status != active || !snapshot.Healthy || snapshot.Observed == nil {
		replyFailure(w, errNoPromotion)
		return
	}
	lock := o.serviceLock(snapshot.Service)
	lock.Lock()
	defer lock.Unlock()
	// A waiter may consume permission only for the stage it saw before
	// acquiring the lock, even if new health arrives after a concurrent apply.
	r, err := o.stagePromotion(snapshot.ID, *snapshot.Observed)
	if err != nil {
		replyFailure(w, err)
		return
	}
	o.advanceAndReply(w, req, &r, http.StatusOK)
}

func (o *orchestrator) abort(w http.ResponseWriter, req *http.Request) {
	id := rolloutID(req)
	r, err := o.stageAbort(id)
	if err != nil {
		replyFailure(w, err)
		return
	}
	code := http.StatusOK
	if r.needsWork() {
		// The sweep picks up the rollback once the outgoing apply finishes.
		code = http.StatusAccepted
	}
	reply(w, code, r.rolloutView)
}

// Once a transition is accepted in bbolt, transient cluster failure changes
// when it settles, not whether the service owns it.
func (o *orchestrator) advanceAndReply(w http.ResponseWriter, req *http.Request, r *rollout, code int) {
	if err := o.reconcile(req.Context(), r); err != nil {
		log.Printf("rollout %q deferred: %v", r.ID, err)
		code = http.StatusAccepted
	}
	reply(w, code, r.rolloutView)
}
