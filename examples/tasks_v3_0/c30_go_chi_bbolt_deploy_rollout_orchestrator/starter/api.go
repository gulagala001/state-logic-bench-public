package main

import (
	"encoding/json"
	"net/http"
	"slices"

	"github.com/go-chi/chi/v5"
)

func reply(w http.ResponseWriter, code int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(value)
}

func (o *orchestrator) create(w http.ResponseWriter, req *http.Request) {
	var input request
	if json.NewDecoder(req.Body).Decode(&input) != nil || !input.valid() {
		http.Error(w, "invalid rollout", 400)
		return
	}
	prior, err := o.load(input.ID)
	if err != nil {
		http.Error(w, err.Error(), 500)
		return
	}
	if prior != nil {
		if prior.Service != input.Service || prior.Target != input.Target || !slices.Equal(prior.Stages, input.Stages) {
			http.Error(w, "rollout ID already used", 409)
			return
		}
		reply(w, 200, prior)
		return
	}
	current, err := o.state(input.Service)
	if err != nil {
		http.Error(w, err.Error(), 503)
		return
	}
	baseline := current.Stable
	if current.Percent == 100 {
		baseline = current.Target
	}
	r := &rollout{request: input, Status: "pending", Baseline: baseline, Revision: current.Revision}
	if err := o.save(r); err != nil {
		http.Error(w, err.Error(), 500)
		return
	}
	if err := o.apply(r, r.Stages[0]); err != nil {
		reply(w, 202, r)
		return
	}
	reply(w, 201, r)
}

func (o *orchestrator) lookup(w http.ResponseWriter, req *http.Request) *rollout {
	r, err := o.load(chi.URLParam(req, "id"))
	if err != nil {
		http.Error(w, err.Error(), 500)
		return nil
	}
	if r == nil {
		http.NotFound(w, req)
	}
	return r
}

func (o *orchestrator) get(w http.ResponseWriter, req *http.Request) {
	if r := o.lookup(w, req); r != nil {
		reply(w, 200, r)
	}
}

func (o *orchestrator) health(w http.ResponseWriter, req *http.Request) {
	r := o.lookup(w, req)
	if r == nil {
		return
	}
	var report struct {
		Healthy *bool `json:"healthy"`
	}
	if json.NewDecoder(req.Body).Decode(&report) != nil || report.Healthy == nil {
		http.Error(w, "expected health signal", 400)
		return
	}
	if r.Status != "active" {
		http.Error(w, "rollout is not active", 409)
		return
	}
	r.Healthy = *report.Healthy
	if err := o.save(r); err != nil {
		http.Error(w, err.Error(), 500)
		return
	}
	reply(w, 200, r)
}

func (o *orchestrator) promote(w http.ResponseWriter, req *http.Request) {
	r := o.lookup(w, req)
	if r == nil {
		return
	}
	if r.Status != "active" || !r.Healthy {
		http.Error(w, "rollout is not ready", 409)
		return
	}
	index := slices.Index(r.Stages, r.Percent)
	if index < 0 || index+1 == len(r.Stages) {
		http.Error(w, "no next stage", 409)
		return
	}
	if err := o.apply(r, r.Stages[index+1]); err != nil {
		http.Error(w, err.Error(), 503)
		return
	}
	reply(w, 200, r)
}

func (o *orchestrator) abort(w http.ResponseWriter, req *http.Request) {
	r := o.lookup(w, req)
	if r == nil {
		return
	}
	if r.Status == "aborted" {
		reply(w, 200, r)
		return
	}
	if r.Status == "completed" {
		http.Error(w, "rollout already completed", 409)
		return
	}
	r.Status = "aborting"
	if err := o.save(r); err != nil {
		http.Error(w, err.Error(), 500)
		return
	}
	if err := o.apply(r, 0); err != nil {
		reply(w, 202, r)
		return
	}
	reply(w, 200, r)
}
