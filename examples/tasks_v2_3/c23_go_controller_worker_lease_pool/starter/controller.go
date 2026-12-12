package main

import (
	"encoding/json"
	"errors"
	"log"
	"math"
	"net/http"
	"strings"
	"sync"
	"time"
)

const (
	queued    = "queued"
	running   = "running"
	succeeded = "succeeded"
	canceled  = "canceled"

	maxDurationMS = math.MaxInt64 / int64(time.Millisecond)
)

// The public submission and reply fields are flat. The controller accepts
// the five input fields; clients don't set status, worker, result or receipt.
type jobInput struct {
	ID      string `json:"id"`
	Tenant  string `json:"tenant"`
	Queue   string `json:"queue"`
	Payload string `json:"payload"`
	WorkMS  int64  `json:"work_ms"`
}

func (j jobInput) validate() error {
	if strings.TrimSpace(j.ID) == "" || strings.TrimSpace(j.Tenant) == "" || strings.TrimSpace(j.Queue) == "" {
		return errors.New("id, tenant and queue are required")
	}
	if j.WorkMS < 0 || j.WorkMS > maxDurationMS {
		return errors.New("work_ms is out of range")
	}
	return nil
}

type job struct {
	jobInput
	Status  string `json:"status"`
	Worker  string `json:"worker"`  // Current owner's label while running.
	Result  string `json:"result"`  // Lower-case SHA-256 of the UTF-8 payload.
	Receipt string `json:"receipt"` // The sink's receipt on success.
}

type controller struct {
	mu    sync.Mutex
	store *jobStore
	lease time.Duration
}

func openController(dir string, lease time.Duration) (*controller, error) {
	store, err := openJobStore(dir)
	if err != nil {
		return nil, err
	}
	return &controller{store: store, lease: lease}, nil
}

func (c *controller) routes() http.Handler {
	mux := http.NewServeMux()
	// Public API: health is ready once the controller has loaded its state.
	// Submit returns the current job for identical data; IDs are global.
	// Get and cancel both return a job on success, not an envelope.
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusOK) })
	mux.HandleFunc("POST /jobs", c.submit)
	mux.HandleFunc("GET /jobs/{id}", c.get)
	mux.HandleFunc("POST /jobs/{id}/cancel", c.cancel)
	// Worker transport is private to this prototype.
	mux.HandleFunc("POST /internal/claim", c.claim)
	mux.HandleFunc("POST /internal/complete", c.complete)
	return mux
}

func (c *controller) submit(w http.ResponseWriter, r *http.Request) {
	var input jobInput
	if !decodeBody(w, r, &input) {
		return
	}
	if err := input.validate(); err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if i, found := c.store.find(input.ID); found {
		prior := c.store.jobs[i].Job
		if prior.jobInput != input {
			http.Error(w, "job ID already has different data", http.StatusConflict)
			return
		}
		writeJSON(w, prior)
		return
	}
	c.save(w, len(c.store.jobs), storedJob{Job: job{jobInput: input, Status: queued}})
}

func (c *controller) get(w http.ResponseWriter, r *http.Request) {
	c.mu.Lock()
	i, found := c.store.find(r.PathValue("id"))
	var row job
	if found {
		row = c.store.jobs[i].Job
	}
	c.mu.Unlock()
	if !found {
		http.Error(w, "unknown job", http.StatusNotFound)
		return
	}
	writeJSON(w, row)
}

func (c *controller) cancel(w http.ResponseWriter, r *http.Request) {
	c.mu.Lock()
	defer c.mu.Unlock()
	i, found := c.store.find(r.PathValue("id"))
	if !found {
		http.Error(w, "unknown job", http.StatusNotFound)
		return
	}
	row := c.store.jobs[i]
	switch row.Job.Status {
	case queued:
		row.Job.Status = canceled
		c.save(w, i, row)
	case running:
		// The prototype only cancels work that hasn't been handed out.
		http.Error(w, "job is already running", http.StatusConflict)
	default:
		writeJSON(w, row.Job)
	}
}

type claimRequest struct {
	Worker string `json:"worker"`
	Queue  string `json:"queue"`
}

func (c *controller) claim(w http.ResponseWriter, r *http.Request) {
	var req claimRequest
	if !decodeBody(w, r, &req) {
		return
	}
	if strings.TrimSpace(req.Worker) == "" || strings.TrimSpace(req.Queue) == "" {
		http.Error(w, "worker and queue are required", http.StatusBadRequest)
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for i, row := range c.store.jobs {
		if row.Job.Status == queued && row.Job.Queue == req.Queue {
			row.Job.Status, row.Job.Worker = running, req.Worker
			row.ValidUntil = time.Now().Add(c.lease).UnixMilli()
			c.save(w, i, row)
			return
		}
	}
	w.WriteHeader(http.StatusNoContent)
}

// Completion is a private notification from the worker after a sink write.
func (c *controller) complete(w http.ResponseWriter, r *http.Request) {
	var record sinkRecord
	if !decodeBody(w, r, &record) {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	i, found := c.store.find(record.ID)
	if !found {
		http.Error(w, "unknown job", http.StatusNotFound)
		return
	}
	row := c.store.jobs[i]
	if row.Job.Status != running || row.Job.Worker != record.Worker || time.Now().UnixMilli() >= row.ValidUntil {
		http.Error(w, "no matching live assignment", http.StatusConflict)
		return
	}
	if record.Receipt == "" || record.Result == "" || record.Tenant != row.Job.Tenant || record.Queue != row.Job.Queue {
		http.Error(w, "result record doesn't match the job", http.StatusBadRequest)
		return
	}
	row.Job.Status, row.Job.Result, row.Job.Receipt = succeeded, record.Result, record.Receipt
	row.ValidUntil = 0
	c.save(w, i, row)
}

func (c *controller) save(w http.ResponseWriter, i int, row storedJob) {
	if err := c.store.save(i, row); err != nil {
		log.Printf("save job: %v", err)
		http.Error(w, "could not save job", http.StatusInternalServerError)
		return
	}
	writeJSON(w, row.Job)
}

func decodeBody(w http.ResponseWriter, r *http.Request, out any) bool {
	if err := json.NewDecoder(r.Body).Decode(out); err != nil {
		http.Error(w, "invalid JSON body", http.StatusBadRequest)
		return false
	}
	return true
}

func writeJSON(w http.ResponseWriter, out any) {
	w.Header().Set("Content-Type", "application/json")
	if err := json.NewEncoder(w).Encode(out); err != nil {
		log.Printf("write response: %v", err)
	}
}
