package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"math/big"
	"unicode/utf8"
)

const (
	pending   = "pending"
	leased    = "leased"
	completed = "completed"
	failed    = "failed"
)

type run struct {
	ID         int64  `json:"run_id"`
	Status     string `json:"status"`
	Worker     string `json:"worker"`
	Token      int64  `json:"token"`
	LeaseUntil int64  `json:"lease_until_ms"`
}

type jobConfig struct {
	ID       string `json:"job_id"`
	Interval int64  `json:"interval_ms"`
	TTL      int64  `json:"lease_ttl_ms"`
	Serial   bool   `json:"forbid_overlap"`
}

// An accepted tick materializes a contiguous extent of slots. Slots without
// lease history are represented implicitly, so a big clock jump does not
// require allocating or logging an object for every pending run.
type job struct {
	config    jobConfig
	anchor    int64
	slots     int64
	finished  int64 // number of terminal slots at the front of a serial job
	lastToken int64
	touched   map[int64]run
}

func (j *job) at(id int64) run {
	if r, found := j.touched[id]; found {
		return r
	}
	return run{ID: id, Status: pending}
}

func (j *job) slot(n int64) int64 {
	// Callers use a 1-based slot number <= slots, so the timestamp is
	// bounded by the tick time at which that slot was made due.
	return j.anchor + n*j.config.Interval
}

func (j *job) inspect(w io.Writer) error {
	b := bufio.NewWriter(w)
	config, err := json.Marshal(j.config)
	if err != nil {
		return err
	}
	if _, err := b.Write(config[:len(config)-1]); err != nil {
		return err
	}
	if _, err := b.WriteString(`,"runs":[`); err != nil {
		return err
	}
	for i := int64(0); i < j.slots; i++ {
		if i != 0 {
			if err := b.WriteByte(','); err != nil {
				return err
			}
		}
		row, err := json.Marshal(j.at(j.slot(i + 1)))
		if err != nil {
			return err
		}
		if _, err := b.Write(row); err != nil {
			return err
		}
	}
	if _, err := b.WriteString("]}\n"); err != nil {
		return err
	}
	return b.Flush()
}

// The log records accepted requests, not successive snapshots.
type change struct {
	Op       string `json:"op"`
	Now      int64  `json:"time"`
	Job      string `json:"job,omitempty"`
	Worker   string `json:"worker,omitempty"`
	Interval int64  `json:"interval,omitempty"`
	TTL      int64  `json:"ttl,omitempty"`
	Serial   bool   `json:"serial,omitempty"`
	Run      int64  `json:"run,omitempty"`
	Token    int64  `json:"token,omitempty"`
}

func (c change) validate() error {
	if c.Now < 0 {
		return errors.New("a nonnegative --now-ms is required")
	}
	if !utf8.ValidString(c.Job) || !utf8.ValidString(c.Worker) {
		return errors.New("job and worker IDs must be valid UTF-8")
	}
	switch c.Op {
	case "register":
		if c.Job == "" || c.Interval <= 0 || c.TTL <= 0 || c.Worker != "" || c.Run != 0 || c.Token != 0 {
			return errors.New("registration requires a job ID, positive interval and positive lease TTL")
		}
	case "tick":
		if c.Job != "" || c.Worker != "" || c.Interval != 0 || c.TTL != 0 || c.Serial || c.Run != 0 || c.Token != 0 {
			return errors.New("tick does not take job or run arguments")
		}
	case "acquire", "heartbeat", "complete", "fail":
		if c.Job == "" || c.Worker == "" || c.Run <= 0 || c.Interval != 0 || c.TTL != 0 || c.Serial {
			return errors.New("operation requires a job ID, run ID and worker")
		}
		if (c.Op == "acquire" && c.Token != 0) || (c.Op != "acquire" && c.Token <= 0) {
			return errors.New("invalid fencing token argument")
		}
	default:
		return fmt.Errorf("unknown mutation %q", c.Op)
	}
	return nil
}

type schedule struct {
	clock int64
	jobs  map[string]*job
}

func emptySchedule() *schedule {
	return &schedule{jobs: make(map[string]*job)}
}

type okReply struct {
	OK bool `json:"ok"`
}

type tickReply struct {
	Created *big.Int `json:"created"`
}

func (s *schedule) apply(c change) (any, error) {
	if err := c.validate(); err != nil {
		return nil, err
	}
	if c.Now < s.clock {
		return nil, errors.New("time is older than the committed clock")
	}

	var reply any
	id := c.Job
	switch c.Op {
	case "register":
		config := jobConfig{ID: id, Interval: c.Interval, TTL: c.TTL, Serial: c.Serial}
		if current := s.jobs[id]; current != nil {
			if current.config != config {
				return nil, fmt.Errorf("conflicting registration for %q", id)
			}
		} else {
			s.jobs[id] = &job{config: config, anchor: c.Now, touched: make(map[int64]run)}
		}
		reply = okReply{true}
	case "tick":
		var total, delta big.Int
		for _, j := range s.jobs {
			// Division counts exactly the positive multiples of the interval no
			// later than now. It never adds an interval to a near-limit anchor.
			due := (c.Now - j.anchor) / j.config.Interval
			total.Add(&total, delta.SetInt64(due-j.slots))
			j.slots = due
		}
		reply = tickReply{&total}
	default:
		j := s.jobs[id]
		if j == nil {
			return nil, fmt.Errorf("unknown job %q", id)
		}
		r, err := j.changeLease(c)
		if err != nil {
			return nil, err
		}
		reply = r
	}
	s.clock = c.Now
	return reply, nil
}

func (j *job) changeLease(c change) (run, error) {
	distance := c.Run - j.anchor
	if distance <= 0 || distance%j.config.Interval != 0 || distance/j.config.Interval > j.slots {
		return run{}, errors.New("run has not been scheduled")
	}
	r := j.at(c.Run)
	worker := c.Worker
	live := r.Status == leased && c.Now < r.LeaseUntil

	switch c.Op {
	case "acquire":
		if live || r.Status == failed || r.Status == completed {
			return run{}, errors.New("run is not claimable")
		}
		if j.config.Serial && distance/j.config.Interval-1 != j.finished {
			return run{}, errors.New("an older run is unfinished")
		}
		if j.lastToken == math.MaxInt64 {
			return run{}, errors.New("job fencing tokens are exhausted")
		}
	default:
		if !live || r.Worker != worker || r.Token != c.Token {
			return run{}, errors.New("worker does not hold the current live lease")
		}
	}

	if c.Op == "acquire" || c.Op == "heartbeat" {
		if c.Now > math.MaxInt64-j.config.TTL {
			return run{}, errors.New("lease expiration is outside the int64 range")
		}
		r.LeaseUntil = c.Now + j.config.TTL
	}
	switch c.Op {
	case "acquire":
		j.lastToken++
		r.Status, r.Worker, r.Token = leased, worker, j.lastToken
	case "complete", "fail":
		r.Status = completed
		if c.Op == "fail" {
			r.Status = failed
		}
		if j.config.Serial {
			j.finished++
		}
	}
	j.touched[c.Run] = r
	return r, nil
}
