package main

import (
	"context"
	"fmt"
	"log"
	"math"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

const (
	claimPath  = "/_pool/claim"
	renewPath  = "/_pool/renew"
	finishPath = "/_pool/finish"
)

var (
	missingJob       = problem(http.StatusNotFound, "job not found")
	lostLease        = problem(http.StatusConflict, "lease no longer owned")
	alreadySucceeded = problem(http.StatusConflict, "job already succeeded")
)

type controller struct {
	ctx     context.Context
	halt    context.CancelFunc
	disk    *store
	sink    sinkClient
	leaseMS int64

	// Only short local state changes take mu. No Sink call runs under it.
	mu         sync.Mutex
	jobs       map[string]savedJob
	active     map[string]map[string]struct{} // queue -> nonterminal job IDs
	revoking   map[string]chan struct{}
	background sync.WaitGroup
	storageErr error
}

func newController(ctx context.Context, halt context.CancelFunc, disk *store, jobs map[string]savedJob, sink sinkClient, leaseMS int64) *controller {
	c := &controller{ctx: ctx, halt: halt, disk: disk, jobs: jobs, sink: sink, leaseMS: leaseMS,
		active: make(map[string]map[string]struct{}), revoking: make(map[string]chan struct{})}
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, j := range jobs {
		c.index(j)
		if j.CancelPending {
			c.startRevokeLocked(j)
		}
	}
	return c
}

func (c *controller) index(j savedJob) {
	if j.active() {
		if c.active[j.Queue] == nil {
			c.active[j.Queue] = make(map[string]struct{})
		}
		c.active[j.Queue][j.ID] = struct{}{}
	} else {
		delete(c.active[j.Queue], j.ID)
		if len(c.active[j.Queue]) == 0 {
			delete(c.active, j.Queue)
		}
	}
}

// The mutex serializes validation, durability and publication of a state
// transition. A failed write can have renamed its file before returning an
// error. Stop instead of issuing new epochs from the older in-memory copy.
func (c *controller) saveLocked(j savedJob) error {
	if c.ctx.Err() != nil {
		return c.ctx.Err()
	}
	if err := c.disk.save(j); err != nil {
		c.storageErr = fmt.Errorf("persist job %q: %w", j.ID, err)
		c.halt()
		return c.storageErr
	}
	c.jobs[j.ID] = j
	c.index(j)
	return nil
}

func (c *controller) submit(x Submission) (Job, error) {
	if err := x.validate(); err != nil {
		return Job{}, problem(400, err.Error())
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if j, ok := c.jobs[x.ID]; ok {
		if j.Submission != x {
			return Job{}, problem(409, "job ID already belongs to different work")
		}
		return j.Job, nil
	}
	j := savedJob{Job: Job{Submission: x, Status: queued}, EnqueuedAt: time.Now().UnixMilli()}
	return j.Job, c.saveLocked(j)
}

func (c *controller) get(id string) (Job, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	j, ok := c.jobs[id]
	if !ok {
		return Job{}, missingJob
	}
	return j.Job, nil
}

func (c *controller) claim(req claimRequest) (assignment, bool, error) {
	if !label(req.Worker) || !label(req.Queue) {
		return assignment{}, false, problem(400, "worker and queue required")
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	now := time.Now().UnixMilli()
	var chosen savedJob
	for id := range c.active[req.Queue] {
		j := c.jobs[id]
		if j.claimable(now) && (chosen.ID == "" || j.EnqueuedAt < chosen.EnqueuedAt ||
			(j.EnqueuedAt == chosen.EnqueuedAt && j.ID < chosen.ID)) {
			chosen = j
		}
	}
	if chosen.ID == "" {
		return assignment{}, false, nil
	}
	if chosen.Epoch == math.MaxInt64 {
		return assignment{}, false, problem(503, "job epoch space exhausted")
	}
	chosen.Status, chosen.Worker = running, req.Worker
	chosen.Epoch++
	chosen.LeaseUntil = now + c.leaseMS
	if err := c.saveLocked(chosen); err != nil {
		return assignment{}, false, err
	}
	return assignment{chosen.Submission, chosen.Worker, chosen.Epoch, lease{chosen.LeaseUntil, c.leaseMS}}, true, nil
}

func (c *controller) renew(o owner) (lease, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	j := c.jobs[o.ID]
	now := time.Now().UnixMilli()
	if !j.ownedBy(o, now) {
		return lease{}, lostLease
	}
	until := now + c.leaseMS
	if until > j.LeaseUntil {
		j.LeaseUntil = until
		if err := c.saveLocked(j); err != nil {
			return lease{}, err
		}
	}
	return lease{j.LeaseUntil, c.leaseMS}, nil
}

func (c *controller) finish(req finishRequest) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	j := c.jobs[req.ID]
	if !j.ownedBy(req.owner, time.Now().UnixMilli()) {
		return lostLease
	}
	if !req.Record.matches(j.Submission, j.Epoch) ||
		(req.Record.Epoch == j.Epoch && req.Record.Worker != j.Worker) {
		return problem(409, "Sink record does not match assignment")
	}
	j.settle(req.Record)
	return c.saveLocked(j)
}

func (c *controller) requestCancel(ctx context.Context, id string) (Job, error) {
	done, job, err := c.beginCancel(id)
	if done == nil || err != nil {
		return job, err
	}
	timer := time.NewTimer(4 * time.Second)
	defer timer.Stop()
	select {
	case <-done:
		job, err := c.get(id)
		if err != nil {
			return Job{}, err
		}
		switch job.Status {
		case canceled:
			return job, nil
		case succeeded:
			return Job{}, alreadySucceeded
		default:
			return Job{}, problem(503, "cancellation is still reconciling")
		}
	case <-timer.C:
		return Job{}, problem(503, "cancellation is still reconciling")
	case <-ctx.Done():
		return Job{}, ctx.Err()
	case <-c.ctx.Done():
		return Job{}, c.ctx.Err()
	}
}

func (c *controller) beginCancel(id string) (<-chan struct{}, Job, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.ctx.Err() != nil {
		return nil, Job{}, c.ctx.Err()
	}
	j, ok := c.jobs[id]
	if !ok {
		return nil, Job{}, missingJob
	}
	switch j.Status {
	case succeeded:
		return nil, Job{}, alreadySucceeded
	case canceled:
		return nil, j.Job, nil
	case queued:
		j.cancel()
		return nil, j.Job, c.saveLocked(j)
	}
	if !j.CancelPending {
		if j.Epoch == math.MaxInt64 {
			return nil, Job{}, problem(503, "job epoch space exhausted")
		}
		// If we crash anywhere after this fsync, startup repeats the same
		// revocation and reconciles. The old owner is no longer locally valid.
		j.CancelPending, j.LeaseUntil, j.Epoch = true, 0, j.Epoch+1
		if err := c.saveLocked(j); err != nil {
			return nil, Job{}, err
		}
	}
	return c.startRevokeLocked(j), Job{}, nil
}

func (c *controller) startRevokeLocked(j savedJob) <-chan struct{} {
	if done, ok := c.revoking[j.ID]; ok {
		return done
	}
	done := make(chan struct{})
	c.revoking[j.ID] = done
	c.background.Add(1)
	go func() {
		defer c.background.Done()
		defer func() {
			c.mu.Lock()
			defer c.mu.Unlock()
			delete(c.revoking, j.ID)
			close(done)
		}()
		c.revoke(j)
	}()
	return done
}

func (c *controller) revoke(j savedJob) {
	// Revoke first. A missing result is conclusive only after the old
	// writer can no longer commit. No local lock spans this sequence.
	if !retry(c.ctx, func() bool {
		return c.sink.authorize(c.ctx, j.ID, fence{Epoch: j.Epoch}) == nil
	}) {
		return
	}
	var rec resultRecord
	var found bool
	if !retry(c.ctx, func() bool {
		var err error
		rec, found, err = c.sink.lookup(c.ctx, j.ID)
		return err == nil && (!found || rec.matches(j.Submission, j.Epoch))
	}) {
		return
	}

	c.mu.Lock()
	defer c.mu.Unlock()
	current := c.jobs[j.ID]
	if !current.CancelPending || current.Epoch != j.Epoch {
		return
	}
	if found {
		current.settle(rec)
	} else {
		current.cancel()
	}
	if err := c.saveLocked(current); err != nil && c.storageErr != nil {
		log.Print(err)
	}
}

func retry(ctx context.Context, action func() bool) bool {
	for delay := 40 * time.Millisecond; ctx.Err() == nil; delay = min(delay*2, 500*time.Millisecond) {
		if action() {
			return true
		}
		if !pause(ctx, delay) {
			break
		}
	}
	return false
}

func (c *controller) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	send := func(v any, err error) {
		if err != nil {
			code := status(err)
			message := err.Error()
			if code == 503 {
				message = "temporarily unavailable: " + message
			}
			writeJSON(w, code, map[string]string{"error": message})
		} else if v == nil {
			w.WriteHeader(http.StatusNoContent)
		} else {
			writeJSON(w, http.StatusOK, v)
		}
	}
	decode := func(dst any) bool {
		if err := readJSON(r.Body, maxRequestJSON, dst); err != nil {
			send(nil, problem(400, "invalid JSON request"))
			return false
		}
		return true
	}
	path := r.URL.EscapedPath()
	switch path {
	case "/health":
		if r.Method == "GET" {
			send(map[string]bool{"ok": true}, nil)
			return
		}
	case "/jobs":
		if r.Method == "POST" {
			var x struct {
				ID      string  `json:"id"`
				Tenant  string  `json:"tenant"`
				Queue   string  `json:"queue"`
				Payload *string `json:"payload"`
				WorkMS  *int64  `json:"work_ms"`
			}
			if !decode(&x) {
				return
			}
			if x.Payload == nil || x.WorkMS == nil {
				send(nil, problem(400, "payload and work_ms required"))
				return
			}
			job, err := c.submit(Submission{x.ID, x.Tenant, x.Queue, *x.Payload, *x.WorkMS})
			send(job, err)
			return
		}
	case claimPath:
		if r.Method == "POST" {
			var req claimRequest
			if !decode(&req) {
				return
			}
			v, ok, err := c.claim(req)
			if ok {
				send(v, err)
			} else {
				send(nil, err)
			}
			return
		}
	case renewPath:
		if r.Method == "POST" {
			var req owner
			if !decode(&req) {
				return
			}
			v, err := c.renew(req)
			send(v, err)
			return
		}
	case finishPath:
		if r.Method == "POST" {
			var req finishRequest
			if !decode(&req) {
				return
			}
			send(nil, c.finish(req))
			return
		}
	default:
		if strings.HasPrefix(path, "/jobs/") {
			parts := strings.Split(strings.TrimPrefix(path, "/jobs/"), "/")
			id, err := url.PathUnescape(parts[0])
			if err == nil && label(id) {
				if len(parts) == 1 && r.Method == "GET" {
					job, err := c.get(id)
					send(job, err)
					return
				}
				if len(parts) == 2 && parts[1] == "cancel" && r.Method == "POST" {
					job, err := c.requestCancel(r.Context(), id)
					send(job, err)
					return
				}
			}
		}
	}
	send(nil, problem(404, "unknown endpoint"))
}
