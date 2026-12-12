package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"sync"
	"time"
)

type orchestrator struct {
	store   *store
	cluster *clusterClient
	locks   sync.Map // service -> *sync.Mutex
}

func (o *orchestrator) serviceLock(service string) *sync.Mutex {
	lock, _ := o.locks.LoadOrStore(service, new(sync.Mutex))
	return lock.(*sync.Mutex)
}

// reconcile runs with the service lock held. A successful confirmation either
// opens the next health gate or releases the service; it never queues another
// stage. A rejected/ambiguous apply leaves a durable job for the sweep.
func (o *orchestrator) reconcile(ctx context.Context, r *rollout) error {
	if !r.needsWork() {
		return nil
	}
	latest, err := o.cluster.state(ctx, r.Service)
	if err != nil {
		return err
	}
	if r.Change == nil {
		// The reservation can precede learning the baseline. Only the cluster
		// can tell us what version is currently stable, including after 100%.
		if r.Observed != nil || (latest.Percent != 0 && latest.Percent != 100) {
			return fmt.Errorf("cannot establish a stable baseline for %q", r.Service)
		}
		r.Observed = &latest
		r.Baseline = latest.StableVersion
		if latest.Percent == 100 {
			r.Baseline = latest.TargetVersion
		}
		percent := 0
		if r.Status == pending {
			percent = r.Stages[0]
		}
		r.Change, err = r.nextEffect(latest.Revision, percent)
		if err != nil {
			return err
		}
		if err := o.store.saveWork(r.Status, *r); err != nil {
			return err
		}
	}

	change := r.Change
	switch {
	case latest == change.Effect:
		return o.confirm(r)
	case r.Observed != nil && latest == *r.Observed:
		// The exact predecessor is still visible.
	case change.Displaced != nil && latest == *change.Displaced:
		// A superseded non-final apply won the race to the cluster. The
		// rollback has a strictly higher revision and still wins over it.
	default:
		return fmt.Errorf("unexpected cluster state for %q at revision %d", r.Service, latest.Revision)
	}

	wasUncertain := change.Uncertain
	if !wasUncertain {
		// The exact effect and its possible send must be durable before POST.
		change.Uncertain = true
		if err := o.store.saveWork(r.Status, *r); err != nil {
			return err
		}
	}
	rejected, err := o.cluster.apply(ctx, change.Effect)
	if err == nil {
		return o.confirm(r)
	}
	if rejected && !wasUncertain {
		change.Uncertain = false
		return errors.Join(err, o.store.saveWork(r.Status, *r))
	}
	if !rejected {
		// A loss after commit is common enough to try to resolve inline, but
		// a state outage leaves the intent untouched for later recovery.
		if observed, readErr := o.cluster.state(ctx, r.Service); readErr == nil && observed == change.Effect {
			return o.confirm(r)
		}
	}
	return err
}

func (o *orchestrator) confirm(r *rollout) error {
	next := *r
	effect := next.Change.Effect
	next.Observed = &effect
	next.Percent = effect.Percent
	next.Healthy = false
	next.Change = nil
	switch next.Percent {
	case 0:
		next.Status = aborted
	case 100:
		next.Status = completed
	default:
		next.Status = active
	}
	if err := o.store.saveWork(r.Status, next); err != nil {
		return err
	}
	*r = next
	return nil
}

func (o *orchestrator) health(id string, healthy bool) (rollout, error) {
	snapshot, err := o.store.get(id)
	if err != nil {
		return rollout{}, err
	}
	// Do not queue behind a network apply or treat a pending stage as applied.
	// This CAS also avoids carrying a delayed health write across a commit.
	if snapshot.Status != active || snapshot.Observed == nil {
		return rollout{}, errHealthStage
	}
	return o.store.update(id, func(r *rollout) error {
		if r.Status != active || r.Observed == nil || *r.Observed != *snapshot.Observed {
			return errHealthStage
		}
		r.Healthy = healthy
		return nil
	})
}

func (o *orchestrator) stagePromotion(id string, observed clusterState) (rollout, error) {
	return o.store.update(id, func(r *rollout) error {
		if r.Status != active || !r.Healthy || r.Observed == nil || *r.Observed != observed {
			return errNoPromotion
		}
		for _, percent := range r.Stages {
			if percent <= r.Percent {
				continue
			}
			change, err := r.nextEffect(r.Observed.Revision, percent)
			if err != nil {
				return err
			}
			r.Status, r.Healthy, r.Change = pending, false, change
			return nil
		}
		return errNoPromotion
	})
}

func (o *orchestrator) stageAbort(id string) (rollout, error) {
	// Accept a non-final abort without waiting on the dispatch lock or I/O.
	// This transaction races atomically with arming or confirming the apply.
	return o.store.update(id, func(r *rollout) error {
		switch r.Status {
		case completed:
			return errCompleted
		case aborted, aborting:
			return nil
		}
		oldChange := r.Change
		if oldChange != nil && oldChange.Uncertain && oldChange.Effect.Percent == 100 {
			// A possibly sent final apply must settle before abort can proceed.
			return errFinalUnknown
		}

		r.Status, r.Healthy, r.Change = aborting, false, nil
		if r.Observed != nil {
			after := r.Observed.Revision
			if oldChange != nil && oldChange.Uncertain {
				// A late non-final apply is possible. Fence it with a higher
				// rollback revision and recognize it as a valid predecessor.
				after = oldChange.Effect.Revision
			}
			change, err := r.nextEffect(after, 0)
			if err != nil {
				return err
			}
			if oldChange != nil && oldChange.Uncertain {
				change.Displaced = &oldChange.Effect
			}
			r.Change = change
		}
		return nil
	})
}

const sweepInterval = 150 * time.Millisecond

func (o *orchestrator) sweep(ctx context.Context) {
	ticker := time.NewTicker(sweepInterval)
	defer ticker.Stop()
	var running sync.WaitGroup
	defer running.Wait()
	for {
		items, err := o.store.work()
		if err != nil {
			log.Printf("scan pending rollouts: %v", err)
		}
		for _, item := range items {
			lock := o.serviceLock(item.service)
			if !lock.TryLock() {
				continue
			}
			running.Add(1)
			go func() {
				defer running.Done()
				defer lock.Unlock()
				if r, err := o.store.get(item.id); err == nil {
					_ = o.reconcile(ctx, &r)
				}
			}()
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}
