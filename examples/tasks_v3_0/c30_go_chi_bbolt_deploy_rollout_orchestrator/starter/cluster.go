package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strings"
)

type shift struct {
	ID       string `json:"rollout_id"`
	Service  string `json:"service"`
	Stable   string `json:"stable_version"`
	Target   string `json:"target_version"`
	Percent  int    `json:"percent"`
	Revision int64  `json:"revision"`
	Key      string `json:"idempotency_key"`
}

func (o *orchestrator) state(service string) (shift, error) {
	var current shift
	resp, err := o.client.Get(strings.TrimRight(o.cluster, "/") + "/state/" + url.PathEscape(service))
	if err != nil {
		return current, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return current, fmt.Errorf("cluster state: %s", resp.Status)
	}
	err = json.NewDecoder(resp.Body).Decode(&current)
	return current, err
}

func (o *orchestrator) apply(r *rollout, percent int) error {
	change := shift{ID: r.ID, Service: r.Service, Stable: r.Baseline, Target: r.Target, Percent: percent,
		Revision: r.Revision + 1, Key: fmt.Sprintf("%s/%d", r.ID, r.Revision+1)}
	if percent == 0 {
		change.Target = ""
	}
	payload, err := json.Marshal(change)
	if err != nil {
		return err
	}
	resp, err := o.client.Post(strings.TrimRight(o.cluster, "/")+"/apply", "application/json", bytes.NewReader(payload))
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode/100 != 2 {
		return fmt.Errorf("cluster apply: %s", resp.Status)
	}
	r.Revision, r.Percent, r.Healthy = change.Revision, percent, false
	r.Status = "active"
	switch percent {
	case 0:
		r.Status = "aborted"
	case 100:
		r.Status = "completed"
	}
	return o.save(r)
}
