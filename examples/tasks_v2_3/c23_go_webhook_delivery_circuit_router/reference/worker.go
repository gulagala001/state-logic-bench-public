package main

import (
	"context"
	"log"
	"net/http"
	"sort"
	"sync"
	"time"
)

const (
	leaseDuration    = 1500 * time.Millisecond
	pollInterval     = 40 * time.Millisecond
	retryDelay       = 150 * time.Millisecond
	breakerCooldown  = 800 * time.Millisecond
	failureThreshold = 3
	maxEndpointTasks = 16
)

type endpointKey struct{ tenant, id string }

type assignment struct {
	key          endpointKey
	event        Event
	base         string
	lease        lease
	wasUncertain bool
	allowSend    bool
}

// The durable one-claim-per-endpoint invariant applies across all workers. The
// local scheduler also bounds its goroutines and gives each endpoint a slot of
// its own, so one slow destination does not occupy all capacity.
func runWorker(ctx context.Context, s *store, id string) {
	client := newReceiverClient()
	defer client.CloseIdleConnections()
	ticker := time.NewTicker(pollInterval)
	defer ticker.Stop()
	var work sync.WaitGroup
	defer work.Wait()
	done := make(chan endpointKey, maxEndpointTasks)
	busy := make(map[endpointKey]bool)
	lastServed := make(map[endpointKey]uint64)
	var dispatch uint64

	for ctx.Err() == nil {
		for drain := true; drain; {
			select {
			case key := <-done:
				delete(busy, key)
			default:
				drain = false
			}
		}
		if room := maxEndpointTasks - len(busy); room > 0 {
			keys, err := readyEndpoints(ctx, s, busy, lastServed, room)
			if err != nil && ctx.Err() == nil {
				log.Printf("scan queue: %v", err)
			}
			for _, key := range keys {
				busy[key] = true
				dispatch++
				lastServed[key] = dispatch
				work.Go(func() {
					defer func() { done <- key }()
					if err := processEndpoint(ctx, s, client, key, id); err != nil && ctx.Err() == nil {
						log.Printf("worker %q endpoint %q/%q: %v", id, key.tenant, key.id, err)
					}
				})
			}
		}
		select {
		case <-ctx.Done():
		case <-ticker.C:
		}
	}
}

func readyEndpoints(ctx context.Context, s *store, busy map[endpointKey]bool, lastServed map[endpointKey]uint64, capacity int) ([]endpointKey, error) {
	type candidate struct {
		key   endpointKey
		order uint64
	}
	var candidates []candidate
	err := s.view(ctx, func(st *state) error {
		now := time.Now().UnixMilli()
		for t, endpoints := range st.Endpoints {
			for id, ep := range endpoints {
				key := endpointKey{t, id}
				if busy[key] {
					continue
				}
				if e, _ := ep.next(now); e != nil {
					candidates = append(candidates, candidate{key, e.Order})
				} else if ep.Claim != nil && ep.Claim.Until <= now {
					candidates = append(candidates, candidate{key, 0}) // clean up expired claim
				}
			}
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	// Round-robin among ready endpoints; an old backlog at a persistently
	// failing endpoint cannot forever win against newer healthy work.
	sort.Slice(candidates, func(i, j int) bool {
		a, b := candidates[i], candidates[j]
		if lastServed[a.key] != lastServed[b.key] {
			return lastServed[a.key] < lastServed[b.key]
		}
		return a.order < b.order
	})
	keys := make([]endpointKey, 0, min(len(candidates), capacity))
	for _, c := range candidates[:min(len(candidates), capacity)] {
		keys = append(keys, c.key)
	}
	return keys, nil
}

func (ep *endpointState) next(now int64) (*storedEvent, bool) {
	if ep.Claim != nil && ep.Claim.Until > now {
		return nil, false
	}
	live := ep.Mode == active && (ep.Circuit != open || ep.OpenUntil <= now)
	var waiting *storedEvent
	for _, e := range ep.Events {
		if e.terminal() {
			continue
		}
		if e.PendingUntil != 0 {
			// Don't authorize a new POST until the old request's receiver
			// acceptance window has closed. Its HTTP deadline is not a fence.
			if e.PendingUntil > now || e.RetryAt > now {
				return nil, false
			}
			if live || e.CancelRequested || ep.Mode != active {
				return e, live && !e.CancelRequested
			}
			return nil, false // wait for the breaker before checking and retrying
		}
		if live && !e.CancelRequested && e.RetryAt <= now && (waiting == nil || e.Order < waiting.Order) {
			waiting = e
		}
	}
	return waiting, waiting != nil
}

func claimEndpoint(ctx context.Context, s *store, key endpointKey) (*assignment, error) {
	var claimed *assignment
	err := s.update(ctx, func(st *state) (bool, error) {
		ep := st.endpoint(key.tenant, key.id)
		if ep == nil {
			return false, nil
		}
		now := time.Now().UnixMilli()
		e, send := ep.next(now)
		changed := false
		if ep.Claim != nil && ep.Claim.Until <= now {
			ep.release(ep.Events[ep.Claim.EventID])
			changed = true
			if !send {
				ep.abandonProbe()
			}
		}
		if e == nil {
			return changed, nil
		}
		if send && ep.Circuit == open {
			ep.Circuit = halfOpen
		}
		ep.Claim = &lease{EventID: e.ID, Token: st.nextSerial(), Until: now + leaseDuration.Milliseconds()}
		e.Status = delivering
		claimed = &assignment{key, e.Event, ep.URL, *ep.Claim, e.PendingUntil != 0, send}
		return true, nil
	})
	return claimed, err
}

func (a *assignment) current(st *state) (*endpointState, *storedEvent) {
	ep := st.endpoint(a.key.tenant, a.key.id)
	if ep == nil || ep.Claim == nil || ep.Claim.Token != a.lease.Token || ep.Claim.EventID != a.event.ID || ep.Claim.Until <= time.Now().UnixMilli() {
		return nil, nil
	}
	e := ep.Events[a.event.ID]
	if e == nil || e.Status != delivering {
		return nil, nil
	}
	return ep, e
}

// The send intent is synced before any bytes leave the worker. A takeover can
// distinguish an assigned-but-unsent event from one with a possibly committed
// side effect. Mode/cancel changes are serialized against this authorization.
func prepareSend(ctx context.Context, s *store, a *assignment, absent bool) (bool, error) {
	var send bool
	err := s.update(ctx, func(st *state) (bool, error) {
		ep, e := a.current(st)
		if e == nil {
			return false, nil
		}
		if ep.Mode != active || e.CancelRequested {
			if absent {
				e.PendingUntil = 0 // the preceding lookup began after the old fence
			}
			if e.CancelRequested && e.PendingUntil == 0 {
				ep.finish(e, canceled, nil)
			} else {
				ep.release(e)
			}
			ep.abandonProbe()
			return true, nil
		}
		e.PendingUntil = a.lease.Until
		send = true
		return true, nil
	})
	return send, err
}

func processEndpoint(ctx context.Context, s *store, client *http.Client, key endpointKey, worker string) error {
	a, err := claimEndpoint(ctx, s, key)
	if err != nil || a == nil {
		return err
	}
	target, err := deliveryURL(a.base, a.event)
	if err != nil {
		return settle(ctx, s, a, nil, false, true, false)
	}
	attempt, stop := context.WithDeadline(ctx, time.UnixMilli(a.lease.Until))
	defer stop()

	// A fresh event has no durable send intent; no lookup is necessary. Once
	// an intent exists, only an authoritative miss after expiry allows a retry.
	absent := false
	if a.wasUncertain {
		receipt, missing := lookupDelivery(attempt, client, target)
		if receipt != nil {
			return settle(ctx, s, a, receipt, false, false, false)
		}
		absent = missing
		if !a.allowSend || !absent {
			return settle(ctx, s, a, nil, false, !absent, absent)
		}
	}
	send, err := prepareSend(attempt, s, a, absent)
	if err != nil || !send {
		return err
	}
	result, err := postDelivery(attempt, client, target, a.event, worker, a.lease.Until)
	if err == nil && result.receipt != nil {
		return settle(ctx, s, a, result.receipt, false, false, false)
	}
	if err == nil && result.code == http.StatusGone {
		return settle(ctx, s, a, nil, true, false, false)
	}
	if attempt.Err() != nil || time.Now().UnixMilli() >= a.lease.Until {
		return nil // a stopped or retired worker cannot keep using this lease
	}
	// A disconnect or timeout may hide a commit. A receipt is decisive, but a
	// miss before our own lease expires cannot exclude a later commit.
	receipt, _ := lookupDelivery(attempt, client, target)
	return settle(ctx, s, a, receipt, false, receipt == nil, false)
}

func settle(ctx context.Context, s *store, a *assignment, receipt *string, rejected, failed, absent bool) error {
	return s.update(ctx, func(st *state) (bool, error) {
		ep, e := a.current(st)
		if e == nil {
			return false, nil
		}
		switch {
		case receipt != nil:
			// Lookup-only work can settle an old event while an endpoint is
			// disabled or canceled. It does not bypass an open breaker.
			if a.allowSend {
				ep.healthy()
			}
			ep.finish(e, delivered, receipt)
		case rejected:
			ep.healthy() // a permanent event rejection is not an endpoint outage
			ep.finish(e, dead, nil)
		default:
			now := time.Now().UnixMilli()
			if absent {
				e.PendingUntil = 0
			}
			if failed {
				e.RetryAt = now + retryDelay.Milliseconds()
				if a.allowSend {
					ep.failed(now)
				} else {
					ep.abandonProbe()
				}
			} else {
				ep.abandonProbe()
			}
			if e.CancelRequested && e.PendingUntil == 0 {
				ep.finish(e, canceled, nil)
			} else {
				ep.release(e)
			}
		}
		return true, nil
	})
}

func (ep *endpointState) healthy() {
	ep.Circuit, ep.Failures, ep.OpenUntil = closed, 0, 0
}

func (ep *endpointState) failed(now int64) {
	if ep.Failures < failureThreshold {
		ep.Failures++
	}
	if ep.Circuit == halfOpen || ep.Failures >= failureThreshold {
		ep.Circuit, ep.OpenUntil = open, now+breakerCooldown.Milliseconds()
	}
}

func (ep *endpointState) abandonProbe() {
	if ep.Circuit == halfOpen {
		ep.Circuit = open
	}
}
