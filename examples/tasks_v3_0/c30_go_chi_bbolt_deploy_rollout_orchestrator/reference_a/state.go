package main

import (
	"crypto/sha256"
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

const (
	pending   = "pending"
	active    = "active"
	aborting  = "aborting"
	completed = "completed"
	aborted   = "aborted"
)

var (
	errNotFound     = errors.New("rollout not found")
	errReuse        = errors.New("rollout_id already belongs to a different request")
	errServiceOwned = errors.New("service already has a rollout")
	errHealthStage  = errors.New("no confirmed stage accepting health")
	errNoPromotion  = errors.New("promotion requires an active stage with fresh healthy status")
	errCompleted    = errors.New("completed rollout cannot be aborted")
	errFinalUnknown = errors.New("cannot abort while the final apply is uncertain")
	errSuperseded   = errors.New("apply superseded by abort")
)

type rolloutRequest struct {
	ID            string `json:"rollout_id"`
	Service       string `json:"service"`
	TargetVersion string `json:"target_version"`
	Stages        []int  `json:"stages"`
}

func (r rolloutRequest) valid() bool {
	if r.ID == "" || r.Service == "" || r.TargetVersion == "" || len(r.Stages) == 0 {
		return false
	}
	last := 0
	for _, p := range r.Stages {
		if p <= last || p > 100 {
			return false
		}
		last = p
	}
	return last == 100
}

func (r rolloutRequest) matches(s rolloutRequest) bool {
	return r.ID == s.ID && r.Service == s.Service && r.TargetVersion == s.TargetVersion && slices.Equal(r.Stages, s.Stages)
}

type rolloutView struct {
	rolloutRequest
	Status  string `json:"status"`
	Percent int    `json:"percent"`
}

type rollout struct {
	rolloutView
	Baseline string        `json:"baseline"`
	Observed *clusterState `json:"observed"` // nil until the cluster baseline is known
	Change   *transition   `json:"change"`
	Healthy  bool          `json:"healthy"` // latch for the current confirmed stage only
}

func (r rollout) terminal() bool  { return r.Status == completed || r.Status == aborted }
func (r rollout) needsWork() bool { return r.Status == pending || r.Status == aborting }

type transition struct {
	Effect    clusterState  `json:"effect"`
	Uncertain bool          `json:"uncertain"` // an attempt may have reached the cluster
	Displaced *clusterState `json:"displaced"` // a superseded, possibly sent canary
}

func (r rollout) nextEffect(afterRevision int64, percent int) (*transition, error) {
	if afterRevision == math.MaxInt64 {
		return nil, errors.New("cluster revision exhausted")
	}
	effect := clusterState{
		Service: r.Service, RolloutID: r.ID, StableVersion: r.Baseline,
		Percent: percent, Revision: afterRevision + 1,
	}
	if percent != 0 {
		effect.TargetVersion = r.TargetVersion
	}
	data, err := json.Marshal(effect)
	if err != nil {
		return nil, err
	}
	hash := sha256.Sum256(data)
	effect.IdempotencyKey = hex.EncodeToString(hash[:])
	return &transition{Effect: effect}, nil
}

var (
	rolloutsBucket = []byte("rollouts")
	ownersBucket   = []byte("owners") // service -> sole nonterminal rollout ID
)

type store struct{ db *bolt.DB }

func openStore(dir string) (*store, error) {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	db, err := bolt.Open(filepath.Join(dir, "rollouts.db"), 0600, &bolt.Options{Timeout: time.Second})
	if err != nil {
		return nil, err
	}
	if err := db.Update(func(tx *bolt.Tx) error {
		if _, err := tx.CreateBucketIfNotExists(rolloutsBucket); err != nil {
			return err
		}
		_, err := tx.CreateBucketIfNotExists(ownersBucket)
		return err
	}); err != nil {
		db.Close()
		return nil, err
	}
	return &store{db: db}, nil
}

func dbKey(s string) []byte {
	// The wire uses opaque nonempty strings, not bbolt's bounded key format.
	sum := sha256.Sum256([]byte(s))
	return sum[:]
}

func readRollout(tx *bolt.Tx, id string) (rollout, error) {
	var r rollout
	data := tx.Bucket(rolloutsBucket).Get(dbKey(id))
	if data == nil {
		return r, errNotFound
	}
	err := json.Unmarshal(data, &r)
	return r, err
}

func putRollout(tx *bolt.Tx, r rollout) error {
	data, err := json.Marshal(r)
	if err != nil {
		return err
	}
	return tx.Bucket(rolloutsBucket).Put(dbKey(r.ID), data)
}

func (s *store) get(id string) (r rollout, err error) {
	err = s.db.View(func(tx *bolt.Tx) error {
		r, err = readRollout(tx, id)
		return err
	})
	return
}

func (s *store) reserve(spec rolloutRequest) (r rollout, created bool, err error) {
	err = s.db.Update(func(tx *bolt.Tx) error {
		previous, err := readRollout(tx, spec.ID)
		if err == nil {
			if !previous.rolloutRequest.matches(spec) {
				return errReuse
			}
			r = previous
			return nil
		}
		if !errors.Is(err, errNotFound) {
			return err
		}
		owners := tx.Bucket(ownersBucket)
		key := dbKey(spec.Service)
		// Admission and both records commit together, before any cluster I/O.
		if owners.Get(key) != nil {
			return errServiceOwned
		}
		r = rollout{rolloutView: rolloutView{rolloutRequest: spec, Status: pending}}
		if err := putRollout(tx, r); err != nil {
			return err
		}
		if err := owners.Put(key, []byte(spec.ID)); err != nil {
			return err
		}
		created = true
		return nil
	})
	return
}

func (s *store) update(id string, modify func(*rollout) error) (r rollout, err error) {
	err = s.db.Update(func(tx *bolt.Tx) error {
		current, err := readRollout(tx, id)
		if err != nil {
			return err
		}
		wasTerminal := current.terminal()
		if err := modify(&current); err != nil {
			return err
		}
		if !wasTerminal && current.terminal() {
			// Publishing the terminal state and freeing the service are indivisible.
			owners := tx.Bucket(ownersBucket)
			key := dbKey(current.Service)
			if string(owners.Get(key)) != id {
				return fmt.Errorf("missing service reservation for %q", id)
			}
			if err := owners.Delete(key); err != nil {
				return err
			}
		}
		r = current
		return putRollout(tx, r)
	})
	return
}

// The service lock serializes reconciles, but abort can replace pending work
// with rollback during cluster I/O. A superseded worker must not publish any
// result or clear the rollback's ownership.
func (s *store) saveWork(status string, next rollout) error {
	_, err := s.update(next.ID, func(current *rollout) error {
		if current.Status != status {
			return errSuperseded
		}
		*current = next
		return nil
	})
	return err
}

type workItem struct{ id, service string }

func (s *store) work() ([]workItem, error) {
	var items []workItem
	err := s.db.View(func(tx *bolt.Tx) error {
		return tx.Bucket(ownersBucket).ForEach(func(_, id []byte) error {
			r, err := readRollout(tx, string(id))
			if err != nil {
				return err
			}
			if r.needsWork() {
				items = append(items, workItem{r.ID, r.Service})
			}
			return nil
		})
	})
	return items, err
}
