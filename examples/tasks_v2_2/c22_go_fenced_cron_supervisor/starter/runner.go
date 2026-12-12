package main

import (
	"errors"
	"fmt"
	"math"
)

type run struct {
	ID     int64  `json:"run_id"`
	Status string `json:"status"`
	Worker string `json:"worker"`
	Token  int64  `json:"token"`
	Until  int64  `json:"lease_until_ms"`
}

type job struct {
	ID        string `json:"job_id"`
	Interval  int64  `json:"interval_ms"`
	TTL       int64  `json:"lease_ttl_ms"`
	Forbid    bool   `json:"forbid_overlap"`
	Runs      []*run `json:"runs"`
	LastSlot  int64  `json:"last_slot"`
	LastToken int64  `json:"last_token"`
}

func success() map[string]bool { return map[string]bool{"ok": true} }

func (db database) change(o options) (any, error) {
	j := db.Jobs[o.job]
	switch o.command {
	case "register":
		if o.job == "" || o.interval <= 0 || o.ttl <= 0 {
			return nil, errors.New("registration requires job, interval, and lease TTL")
		}
		if j == nil {
			db.Jobs[o.job] = &job{ID: o.job, Interval: o.interval, TTL: o.ttl,
				Forbid: o.forbid, Runs: []*run{}, LastSlot: o.now}
		} else if j.Interval != o.interval || j.TTL != o.ttl || j.Forbid != o.forbid {
			return nil, errors.New("conflicting registration")
		}
		return success(), nil
	case "tick":
		created := 0
		for _, j := range db.Jobs {
			for o.now-j.LastSlot >= j.Interval {
				j.LastSlot += j.Interval
				j.Runs = append(j.Runs, &run{ID: j.LastSlot, Status: "pending"})
				created++
			}
		}
		return map[string]int{"created": created}, nil
	}
	if j == nil || o.run < 0 || o.worker == "" {
		return nil, fmt.Errorf("valid job, run and worker required")
	}
	for _, r := range j.Runs {
		if r.ID != o.run {
			if o.command == "acquire" && j.Forbid && r.ID < o.run &&
				(r.Status == "pending" || r.Status == "leased") {
				return nil, errors.New("earlier run still outstanding")
			}
			continue
		}
		if o.command == "acquire" {
			if r.Status != "pending" && !(r.Status == "leased" && o.now >= r.Until) {
				return nil, errors.New("run is not available")
			}
			if j.TTL > math.MaxInt64-o.now || j.LastToken == math.MaxInt64 {
				return nil, errors.New("lease out of range")
			}
			j.LastToken++
			r.Status, r.Worker, r.Token, r.Until = "leased", o.worker, j.LastToken, o.now+j.TTL
			return r, nil
		}
		if r.Status != "leased" || o.now >= r.Until || o.token <= 0 {
			return nil, errors.New("no live lease")
		}
		switch o.command {
		case "heartbeat":
			if j.TTL > math.MaxInt64-o.now {
				return nil, errors.New("lease out of range")
			}
			r.Until = o.now + j.TTL
		case "complete":
			r.Status = "completed"
		case "fail":
			r.Status = "failed"
		}
		return r, nil
	}
	return nil, errors.New("unknown run")
}
