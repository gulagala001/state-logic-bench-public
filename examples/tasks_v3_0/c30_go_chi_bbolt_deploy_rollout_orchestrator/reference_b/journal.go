package main

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"slices"
	"time"

	bolt "go.etcd.io/bbolt"
)

// Three append-only tables record the desired effect, its exact wire binding,
// and its eventual disposition. The rollout projection, service owner, and
// outstanding-work index change atomically with that history. Terminal
// projections are retained so an old create never reacquires ownership.
var (
	intents     = []byte("intents")
	bindings    = []byte("bindings")
	settlements = []byte("settlements")
	rollouts    = []byte("rollouts")
	owners      = []byte("service_owners")
	outstanding = []byte("outstanding")
)

type journal struct{ db *bolt.DB }

func openJournal(dir string) (*journal, error) {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	db, err := bolt.Open(filepath.Join(dir, "rollout-journal.db"), 0600, &bolt.Options{Timeout: time.Second})
	if err != nil {
		return nil, err
	}
	if err := db.Update(func(tx *bolt.Tx) error {
		for _, name := range [][]byte{intents, bindings, settlements, rollouts, owners, outstanding} {
			if _, err := tx.CreateBucketIfNotExists(name); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		db.Close()
		return nil, err
	}
	return &journal{db}, nil
}

func numberKey(id uint64) []byte { return binary.BigEndian.AppendUint64(nil, id) }

func nameKey(name string) []byte {
	hash := sha256.Sum256([]byte(name))
	return hash[:]
}

func load[T any](bucket *bolt.Bucket, key []byte) (*T, error) {
	data := bucket.Get(key)
	if data == nil {
		return nil, nil
	}
	var v T
	if err := json.Unmarshal(data, &v); err != nil {
		return nil, err
	}
	return &v, nil
}

func put(bucket *bolt.Bucket, key []byte, v any) error {
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	return bucket.Put(key, data)
}

func appendRecord(tx *bolt.Tx, table []byte, id uint64, v any) error {
	b, key := tx.Bucket(table), numberKey(id)
	if b.Get(key) != nil {
		return fmt.Errorf("journal record already exists: %s/%d", table, id)
	}
	return put(b, key, v)
}

func saveRollout(tx *bolt.Tx, r *rollout) error {
	return put(tx.Bucket(rollouts), nameKey(r.ID), r)
}

// Admission is the only way to create new work. All callers hold the write
// transaction, including while testing the health token or the owner index.
func enqueue(tx *bolt.Tx, r *rollout, percent int, supersedes uint64) error {
	id, err := tx.Bucket(intents).NextSequence()
	if err != nil {
		return err
	}
	if err := appendRecord(tx, intents, id, intent{r.ID, r.Service, percent, supersedes}); err != nil {
		return err
	}
	if err := tx.Bucket(outstanding).Put(nameKey(r.Service), numberKey(id)); err != nil {
		return err
	}
	r.Pending, r.HealthyAt, r.Uncertain = id, 0, false
	r.Status = pending
	if percent == 0 {
		r.Status = aborting
	}
	return saveRollout(tx, r)
}

func (j *journal) create(input request) (view rolloutView, created bool, err error) {
	err = j.db.Update(func(tx *bolt.Tx) error {
		prior, err := load[rollout](tx.Bucket(rollouts), nameKey(input.ID))
		if err != nil {
			return err
		}
		if prior != nil {
			if !prior.request.same(input) {
				return errReusedID
			}
			view = prior.rolloutView
			return nil
		}
		owner, key := tx.Bucket(owners), nameKey(input.Service)
		if owner.Get(key) != nil {
			return errOwned
		}
		if err := owner.Put(key, []byte(input.ID)); err != nil {
			return err
		}
		r := &rollout{rolloutView: rolloutView{request: input}}
		if err := enqueue(tx, r, input.Stages[0], 0); err != nil {
			return err
		}
		view, created = r.rolloutView, true
		return nil
	})
	return
}

func getRollout(tx *bolt.Tx, id string) (*rollout, error) {
	r, err := load[rollout](tx.Bucket(rollouts), nameKey(id))
	if err == nil && r == nil {
		err = errNotFound
	}
	return r, err
}

func (j *journal) get(id string) (view rolloutView, err error) {
	err = j.db.View(func(tx *bolt.Tx) error {
		r, err := getRollout(tx, id)
		if err == nil {
			view = r.rolloutView
		}
		return err
	})
	return
}

func (j *journal) change(id string, action func(*bolt.Tx, *rollout) error) (view rolloutView, err error) {
	err = j.db.Update(func(tx *bolt.Tx) error {
		r, err := getRollout(tx, id)
		if err != nil {
			return err
		}
		if err := action(tx, r); err != nil {
			return err
		}
		view = r.rolloutView
		return nil
	})
	return
}

func (j *journal) health(id string, healthy bool) (rolloutView, error) {
	return j.change(id, func(tx *bolt.Tx, r *rollout) error {
		if r.Status != active || r.Pending != 0 {
			return errNotReady
		}
		r.HealthyAt = 0
		if healthy {
			r.HealthyAt = r.Anchor.Revision
		}
		return saveRollout(tx, r)
	})
}

func (j *journal) promote(id string) (rolloutView, error) {
	return j.change(id, func(tx *bolt.Tx, r *rollout) error {
		if r.Status != active || r.Pending != 0 || r.HealthyAt != r.Anchor.Revision {
			return errNotReady
		}
		stage := slices.Index(r.Stages, r.Percent)
		if stage < 0 || stage+1 >= len(r.Stages) {
			return errNotReady
		}
		return enqueue(tx, r, r.Stages[stage+1], 0)
	})
}

func readIntent(tx *bolt.Tx, id uint64) (*intent, error) {
	i, err := load[intent](tx.Bucket(intents), numberKey(id))
	if err == nil && i == nil {
		err = fmt.Errorf("missing intent %d", id)
	}
	return i, err
}

func (j *journal) abort(id string) (rolloutView, error) {
	return j.change(id, func(tx *bolt.Tx, r *rollout) error {
		switch r.Status {
		case completed:
			return errFinished
		case aborting, aborted:
			return nil
		}
		if r.Pending != 0 {
			i, err := readIntent(tx, r.Pending)
			if err != nil {
				return err
			}
			// prepare() and abort serialize through bbolt. Once a final
			// effect is armed we cannot promise rollback unless rejection
			// is known; if abort wins first, prepare cannot arm that effect.
			if i.Percent == 100 && r.Uncertain {
				return errFinal
			}
			if err := appendRecord(tx, settlements, r.Pending, "superseded"); err != nil {
				return err
			}
		}
		return enqueue(tx, r, 0, r.Pending)
	})
}

type workItem struct {
	serviceKey string
	id         uint64
}

func (j *journal) work() (items []workItem, err error) {
	err = j.db.View(func(tx *bolt.Tx) error {
		return tx.Bucket(outstanding).ForEach(func(key, value []byte) error {
			if len(value) != 8 {
				return errors.New("invalid outstanding intent number")
			}
			items = append(items, workItem{string(key), binary.BigEndian.Uint64(value)})
			return nil
		})
	})
	return
}

func (j *journal) intent(id uint64) (i *intent, err error) {
	err = j.db.View(func(tx *bolt.Tx) error {
		i, err = readIntent(tx, id)
		return err
	})
	return
}

func (j *journal) updatePending(id uint64, i *intent, apply func(*bolt.Tx, *rollout) error) error {
	return j.db.Update(func(tx *bolt.Tx) error {
		r, err := getRollout(tx, i.RolloutID)
		if err != nil || r.Pending != id {
			return err
		}
		return apply(tx, r)
	})
}

type dispatch struct {
	effect           clusterState
	priorUncertainty bool
}

// Only the reconciler calls prepare. Observe the authoritative receipt and
// persist the exact effect and dispatch fence before starting any outbound
// write. A read outage never reaches this transaction.
func (j *journal) prepare(id uint64, i *intent, latest clusterState) (send *dispatch, err error) {
	err = j.updatePending(id, i, func(tx *bolt.Tx, r *rollout) error {
		bound, err := load[clusterState](tx.Bucket(bindings), numberKey(id))
		if err != nil {
			return err
		}
		if bound != nil && latest == *bound {
			return settle(tx, r, id, latest)
		}
		if r.Anchor == nil {
			r.Baseline = latest.Stable
			switch latest.Percent {
			case 0:
			case 100:
				r.Baseline = latest.Target
			default:
				return errors.New("cannot take a baseline from an unsettled external rollout")
			}
			r.Anchor = &latest
		}
		if latest != *r.Anchor {
			// A canceled canary write may have landed while we accepted
			// abort. A rollback may follow that exact effect too, but no
			// other unrecognized cluster history can be overwritten.
			var superseded *clusterState
			if i.Supersedes != 0 {
				superseded, err = load[clusterState](tx.Bucket(bindings), numberKey(i.Supersedes))
				if err != nil {
					return err
				}
			}
			if superseded == nil || latest != *superseded {
				return errors.New("cluster state does not match journal history")
			}
		}
		if bound == nil {
			// The high-water mark includes superseded writes, not just
			// confirmed ones. A delayed canary cannot overwrite rollback.
			base := max(r.High, latest.Revision)
			if base == math.MaxInt64 {
				return errors.New("cluster revision exhausted")
			}
			var key [16]byte
			if _, err := rand.Read(key[:]); err != nil {
				return err
			}
			bound = &clusterState{Service: r.Service, ID: r.ID, Stable: r.Baseline,
				Target: r.Target, Percent: i.Percent, Revision: base + 1, Key: hex.EncodeToString(key[:])}
			if i.Percent == 0 {
				bound.Target = ""
			}
			if err := appendRecord(tx, bindings, id, bound); err != nil {
				return err
			}
			r.High = bound.Revision
		}
		send = &dispatch{effect: *bound, priorUncertainty: r.Uncertain}
		r.Uncertain = true
		return saveRollout(tx, r)
	})
	return
}

func settle(tx *bolt.Tx, r *rollout, id uint64, applied clusterState) error {
	if err := appendRecord(tx, settlements, id, "applied"); err != nil {
		return err
	}
	r.Anchor, r.Percent = &applied, applied.Percent
	r.Pending, r.HealthyAt, r.Uncertain = 0, 0, false
	r.Status = active
	switch applied.Percent {
	case 0:
		r.Status = aborted
	case 100:
		r.Status = completed
	}
	key := nameKey(r.Service)
	if err := tx.Bucket(outstanding).Delete(key); err != nil {
		return err
	}
	if r.Status != active {
		if err := tx.Bucket(owners).Delete(key); err != nil {
			return err
		}
	}
	return saveRollout(tx, r)
}

func (j *journal) confirm(id uint64, i *intent, effect clusterState) error {
	return j.updatePending(id, i, func(tx *bolt.Tx, r *rollout) error {
		return settle(tx, r, id, effect)
	})
}

func (j *journal) reject(id uint64, i *intent, send *dispatch) error {
	if send.priorUncertainty {
		// This response says nothing about a previously lost response.
		return nil
	}
	return j.updatePending(id, i, func(tx *bolt.Tx, r *rollout) error {
		r.Uncertain = false
		return saveRollout(tx, r)
	})
}
