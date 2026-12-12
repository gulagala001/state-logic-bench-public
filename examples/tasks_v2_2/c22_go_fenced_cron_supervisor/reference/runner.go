package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"math/big"
	"strconv"
	"unicode/utf8"
)

const (
	pending   = "pending"
	leased    = "leased"
	completed = "completed"
	failed    = "failed"
)

type run struct {
	ID     int64  `json:"run_id"`
	Status string `json:"status"`
	Worker string `json:"worker"`
	Token  int64  `json:"token"`
	Until  int64  `json:"lease_until_ms"`
}

type job struct {
	Anchor    int64         `json:"anchor_ms"`
	Interval  int64         `json:"interval_ms"`
	TTL       int64         `json:"lease_ttl_ms"`
	Forbid    bool          `json:"forbid_overlap"`
	Slots     int64         `json:"slots"`
	Runs      map[int64]run `json:"claimed_runs"`
	LastToken int64         `json:"last_token"`

	finished int64 // Derived from the stored runs; used for jobs with FIFO claims.
}

// Ticks materialize a dense prefix of the schedule. Slots without a record in
// Runs are implicitly pending. A long outage, or an extreme virtual clock
// value, need not allocate an object for every missed invocation.
func (j *job) dueAt(now int64) int64 {
	if now <= j.Anchor {
		return 0
	}
	return (now - j.Anchor) / j.Interval
}

func (j *job) slotID(idx int64) int64 {
	// For an ordinal within Slots this is bounded by the last tick time.
	return j.Anchor + idx*j.Interval
}

func (j *job) ordinal(id int64) (int64, bool) {
	if id <= j.Anchor {
		return 0, false
	}
	delta := id - j.Anchor
	idx := delta / j.Interval
	return idx, delta%j.Interval == 0 && idx <= j.Slots
}

func (j *job) isOldestUnfinished(idx int64) bool {
	return idx-1 == j.finished
}

const storeVersion = 1

type database struct {
	Version  int             `json:"version"`
	Clock    int64           `json:"clock_ms"`
	LastTick int64           `json:"last_tick_ms"`
	Jobs     map[string]*job `json:"jobs"`
}

func newDatabase() *database {
	return &database{Version: storeVersion, LastTick: -1, Jobs: make(map[string]*job)}
}

func (db *database) validate() error {
	if db.Version != storeVersion {
		return fmt.Errorf("unsupported schedule version %d", db.Version)
	}
	if db.Clock < 0 || db.LastTick < -1 || db.LastTick > db.Clock || db.Jobs == nil {
		return errors.New("invalid schedule clock or job catalog")
	}
	for id, j := range db.Jobs {
		if id == "" || !utf8.ValidString(id) || j == nil {
			return fmt.Errorf("invalid job %q", id)
		}
		if err := j.validate(db.Clock, db.LastTick); err != nil {
			return fmt.Errorf("job %q: %w", id, err)
		}
	}
	return nil
}

func (j *job) validate(clock, lastTick int64) error {
	if j.Anchor < 0 || j.Anchor > clock || j.Interval <= 0 || j.TTL <= 0 ||
		j.Runs == nil || j.Slots != j.dueAt(lastTick) || j.LastToken < 0 {
		return errors.New("invalid registration, scheduled prefix, or fence counter")
	}
	var maxToken, finished int64
	tokens := make(map[int64]struct{}, len(j.Runs))
	for idx, r := range j.Runs {
		if idx <= 0 || idx > j.Slots || r.ID != j.slotID(idx) {
			return fmt.Errorf("invalid slot at ordinal %d", idx)
		}
		if r.Worker == "" || !utf8.ValidString(r.Worker) || r.Token <= 0 || r.Token > j.LastToken ||
			r.Until < j.TTL || r.Until-j.TTL < r.ID || r.Until-j.TTL > clock {
			return fmt.Errorf("invalid lease metadata for run %d", r.ID)
		}
		if _, exists := tokens[r.Token]; exists {
			return fmt.Errorf("duplicate fencing token %d", r.Token)
		}
		tokens[r.Token] = struct{}{}
		maxToken = max(maxToken, r.Token)
		switch r.Status {
		case completed, failed:
			finished++
		case leased: // Includes expired leases, which remain visible until reclaimed.
		default:
			return fmt.Errorf("invalid stored status %q for run %d", r.Status, r.ID)
		}
	}
	if maxToken != j.LastToken {
		return errors.New("the latest fencing token has no corresponding run")
	}
	if j.Forbid {
		for idx, r := range j.Runs {
			if (r.Status == leased && idx-1 != finished) ||
				(r.Status != leased && idx > finished) {
				return errors.New("FIFO claims must follow the finished prefix")
			}
			if idx > 1 && j.Runs[idx-1].Token >= r.Token {
				return errors.New("FIFO fencing tokens must increase in scheduled order")
			}
		}
	}
	j.finished = finished
	return nil
}

func success() any {
	return struct {
		OK bool `json:"ok"`
	}{true}
}

func (db *database) change(o options) (any, error) {
	j := db.Jobs[o.job]
	switch o.command {
	case "register":
		if j == nil {
			db.Jobs[o.job] = &job{
				Anchor: o.now, Interval: o.interval, TTL: o.ttl, Forbid: o.forbid,
				Runs: make(map[int64]run),
			}
		} else if j.Interval != o.interval || j.TTL != o.ttl || j.Forbid != o.forbid {
			return nil, fmt.Errorf("job %q already has a different configuration", o.job)
		}
		return success(), nil
	case "tick":
		var created, increment big.Int
		for _, j := range db.Jobs {
			due := j.dueAt(o.now)
			created.Add(&created, increment.SetInt64(due-j.Slots))
			j.Slots = due
		}
		db.LastTick = o.now
		return struct {
			Created *big.Int `json:"created"`
		}{&created}, nil
	}
	if j == nil {
		return nil, fmt.Errorf("unknown job %q", o.job)
	}
	idx, ok := j.ordinal(o.run)
	if !ok {
		return nil, fmt.Errorf("unknown run %d for job %q", o.run, o.job)
	}
	r, claimed := j.Runs[idx]
	if !claimed {
		r = run{ID: o.run, Status: pending}
	}
	if o.command == "acquire" {
		if r.Status != pending && !(r.Status == leased && o.now >= r.Until) {
			return nil, errors.New("run is not available for acquisition")
		}
		if j.Forbid && !j.isOldestUnfinished(idx) {
			return nil, errors.New("an older run is unfinished")
		}
		if j.LastToken == math.MaxInt64 {
			return nil, errors.New("fencing token space exhausted")
		}
		until, err := j.leaseUntil(o.now)
		if err != nil {
			return nil, err
		}
		j.LastToken++
		r.Status, r.Worker, r.Token, r.Until = leased, o.worker, j.LastToken, until
	} else {
		if err := authorize(r, o); err != nil {
			return nil, err
		}
		switch o.command {
		case "heartbeat":
			until, err := j.leaseUntil(o.now)
			if err != nil {
				return nil, err
			}
			r.Until = until
		case "complete":
			r.Status = completed
		case "fail":
			r.Status = failed
		default:
			return nil, fmt.Errorf("unsupported mutation %q", o.command)
		}
	}
	j.Runs[idx] = r
	return r, nil
}

func (j *job) leaseUntil(now int64) (int64, error) {
	if j.TTL > math.MaxInt64-now {
		return 0, errors.New("lease expiry is outside the int64 clock range")
	}
	return now + j.TTL, nil
}

func authorize(r run, o options) error {
	if r.Status != leased {
		return errors.New("run is not leased")
	}
	if o.now >= r.Until {
		return errors.New("lease has expired")
	}
	if r.Worker != o.worker || o.token <= 0 || r.Token != o.token {
		return errors.New("worker or fencing token does not match the current lease")
	}
	return nil
}

type inspection struct {
	id string
	j  *job
}

// Stream a single JSON object from a loaded snapshot without holding the file
// lock or constructing the dense run list in memory.
func (v inspection) writeJSON(dst io.Writer) error {
	w := bufio.NewWriter(dst)
	id, err := json.Marshal(v.id)
	if err != nil {
		return err
	}
	j := v.j
	if _, err := fmt.Fprintf(w, `{"job_id":%s,"interval_ms":%d,"lease_ttl_ms":%d,"forbid_overlap":%t,"runs":[`,
		id, j.Interval, j.TTL, j.Forbid); err != nil {
		return err
	}
	var pendingJSON [110]byte
	for count := int64(0); count < j.Slots; count++ {
		idx := count + 1 // This loop never increments past MaxInt64.
		if count != 0 {
			if err := w.WriteByte(','); err != nil {
				return err
			}
		}
		var encoded []byte
		if r, ok := j.Runs[idx]; ok {
			encoded, err = json.Marshal(r)
			if err != nil {
				return err
			}
		} else {
			encoded = append(pendingJSON[:0], `{"run_id":`...)
			encoded = strconv.AppendInt(encoded, j.slotID(idx), 10)
			encoded = append(encoded, `,"status":"pending","worker":"","token":0,"lease_until_ms":0}`...)
		}
		if _, err := w.Write(encoded); err != nil {
			return err
		}
	}
	if _, err := w.WriteString("]}\n"); err != nil {
		return err
	}
	return w.Flush()
}
