package main

import (
	"errors"
	"log"
	"net/http"
	"time"
)

func runWorker(store *store, id string) {
	client := &http.Client{
		Timeout:       2 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	tick := time.NewTicker(200 * time.Millisecond)
	defer tick.Stop()
	for range tick.C {
		if err := deliverOne(store, client, id); err != nil {
			log.Printf("worker %q: %v", id, err)
		}
	}
}

func deliverOne(store *store, client *http.Client, id string) error {
	var key string
	var ev event
	var ep endpoint
	err := store.update(func(s *snapshot) (bool, error) {
		for k, candidate := range s.Events {
			dest := s.Endpoints[endpointKey(candidate.Tenant, candidate.Endpoint)]
			if candidate.Status == queued && dest.Mode == active {
				key, ev, ep = k, candidate, dest
				ev.Status = delivering
				s.Events[key] = ev
				return true, nil
			}
		}
		return false, nil
	})
	if err != nil || key == "" {
		return err
	}

	// This initial worker assumes it is the only sender and that failed
	// requests can be put straight back in the queue.
	receipt, status, postErr := postDelivery(client, ep.URL, ev, id, time.Now().Add(5*time.Second).UnixMilli())
	saveErr := store.update(func(s *snapshot) (bool, error) {
		current := s.Events[key]
		if current.Status != delivering {
			return false, nil
		}
		switch {
		case postErr == nil:
			current.Status, current.Receipt = delivered, receipt
		case status == http.StatusGone:
			current.Status = dead
		default:
			current.Status = queued
		}
		s.Events[key] = current
		return true, nil
	})
	return errors.Join(postErr, saveErr)
}
