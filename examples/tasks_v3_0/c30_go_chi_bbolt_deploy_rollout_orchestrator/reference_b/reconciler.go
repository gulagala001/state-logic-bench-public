package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

const pollInterval = 80 * time.Millisecond

type clusterClient struct {
	base string
	http *http.Client
}

func newClusterClient(base *url.URL) *clusterClient {
	return &clusterClient{
		base: strings.TrimRight(base.String(), "/"),
		http: &http.Client{
			Timeout: 2 * time.Second,
			CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
	}
}

func (c *clusterClient) state(ctx context.Context, service string) (clusterState, error) {
	var state clusterState
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.base+"/state/"+url.PathEscape(service), nil)
	if err != nil {
		return state, err
	}
	res, err := c.http.Do(req)
	if err != nil {
		return state, err
	}
	defer res.Body.Close()
	if res.StatusCode/100 != 2 {
		return state, fmt.Errorf("cluster state: %s", res.Status)
	}
	// All receipt fields must be present, including legitimately empty values
	// at revision zero. Never turn an incomplete response into a baseline.
	var body struct {
		Service  *string `json:"service"`
		ID       *string `json:"rollout_id"`
		Stable   *string `json:"stable_version"`
		Target   *string `json:"target_version"`
		Percent  *int    `json:"percent"`
		Revision *int64  `json:"revision"`
		Key      *string `json:"idempotency_key"`
	}
	if err := json.NewDecoder(io.LimitReader(res.Body, 2<<20)).Decode(&body); err != nil {
		return state, err
	}
	if body.Service == nil || *body.Service != service || body.ID == nil || body.Stable == nil || body.Target == nil ||
		body.Percent == nil || *body.Percent < 0 || *body.Percent > 100 || body.Revision == nil || *body.Revision < 0 || body.Key == nil {
		return state, fmt.Errorf("invalid cluster receipt for %q", service)
	}
	return clusterState{
		Service: *body.Service, ID: *body.ID, Stable: *body.Stable, Target: *body.Target,
		Percent: *body.Percent, Revision: *body.Revision, Key: *body.Key,
	}, nil
}

type applyOutcome int

const (
	unknown applyOutcome = iota
	applied
	rejected
)

func (c *clusterClient) apply(ctx context.Context, effect clusterState) applyOutcome {
	body, err := json.Marshal(effect)
	if err != nil {
		return unknown
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.base+"/apply", bytes.NewReader(body))
	if err != nil {
		return unknown
	}
	req.Header.Set("Content-Type", "application/json")
	res, err := c.http.Do(req)
	if err != nil {
		return unknown
	}
	defer res.Body.Close()
	switch {
	case res.StatusCode/100 == 2:
		return applied
	case res.StatusCode == http.StatusServiceUnavailable:
		// The cluster contract defines 503 as a rejection before commit.
		return rejected
	default:
		return unknown
	}
}

type reconciler struct {
	journal *journal
	cluster *clusterClient
	wake    chan struct{}
}

func (r *reconciler) notify() {
	select {
	case r.wake <- struct{}{}:
	default:
	}
}

// A single scheduler owns outbound writes. It runs at most one attempt per
// service at a time; blocked cluster I/O on one service never holds a bbolt
// transaction or prevents another service from being scheduled.
func (r *reconciler) run(ctx context.Context) {
	defer r.cluster.http.CloseIdleConnections()
	var workers sync.WaitGroup
	defer workers.Wait()
	tick := time.NewTicker(pollInterval)
	defer tick.Stop()
	done := make(chan string)
	busy := make(map[string]bool)
	schedule := func() {
		items, err := r.journal.work()
		if err != nil {
			log.Printf("read outstanding work: %v", err)
			return
		}
		for _, item := range items {
			if ctx.Err() != nil || busy[item.serviceKey] {
				continue
			}
			busy[item.serviceKey] = true
			workers.Add(1)
			go func(item workItem) {
				defer workers.Done()
				if err := r.reconcile(ctx, item.id); err != nil && ctx.Err() == nil {
					log.Printf("reconcile intent %d: %v", item.id, err)
				}
				select {
				case done <- item.serviceKey:
				case <-ctx.Done():
				}
			}(item)
		}
	}
	schedule()
	for {
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
			schedule()
		case <-r.wake:
			schedule()
		case key := <-done:
			delete(busy, key)
		}
	}
}

func (r *reconciler) reconcile(ctx context.Context, id uint64) error {
	i, err := r.journal.intent(id)
	if err != nil {
		return err
	}
	latest, err := r.cluster.state(ctx, i.Service)
	if err != nil || ctx.Err() != nil {
		// Wait for a readable receipt before deciding to apply or retry.
		return nil
	}
	send, err := r.journal.prepare(id, i, latest)
	if err != nil || send == nil {
		return err
	}
	switch r.cluster.apply(ctx, send.effect) {
	case applied:
		return r.journal.confirm(id, i, send.effect)
	case rejected:
		return r.journal.reject(id, i, send)
	default:
		// The committed fence survives a dropped reply and process death.
		// The next attempt starts from GET and never resends a matching receipt.
		return nil
	}
}
