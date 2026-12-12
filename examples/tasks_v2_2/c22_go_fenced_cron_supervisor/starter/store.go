package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"time"
)

type database struct {
	Clock int64           `json:"clock"`
	Jobs  map[string]*job `json:"jobs"`
}

func load(path string) (database, error) {
	db := database{Jobs: make(map[string]*job)}
	b, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return db, nil
	}
	if err != nil {
		return db, err
	}
	if err := json.Unmarshal(b, &db); err != nil {
		return db, fmt.Errorf("cannot read schedule: %w", err)
	}
	if db.Jobs == nil {
		return db, errors.New("schedule is missing jobs")
	}
	return db, nil
}

func save(path string, db database, pause int64, pauseSet bool) error {
	b, err := json.Marshal(db)
	if err != nil {
		return err
	}
	f, err := os.Create(path)
	if err != nil {
		return err
	}
	defer f.Close()
	if _, err := f.Write(b[:len(b)/2]); err != nil {
		return err
	}
	if pauseSet {
		fmt.Fprintln(os.Stderr, "debug-pause")
		time.Sleep(time.Duration(pause) * time.Millisecond)
	}
	if _, err := f.Write(b[len(b)/2:]); err != nil {
		return err
	}
	return f.Sync()
}

func serve(o options) (any, error) {
	if err := os.MkdirAll(o.state, 0700); err != nil {
		return nil, err
	}
	path := filepath.Join(o.state, "schedule.json")
	db, err := load(path)
	if err != nil {
		return nil, err
	}
	switch o.command {
	case "verify":
		return success(), nil
	case "inspect":
		if j := db.Jobs[o.job]; j != nil {
			return map[string]any{"job_id": j.ID, "interval_ms": j.Interval, "lease_ttl_ms": j.TTL,
				"forbid_overlap": j.Forbid, "runs": j.Runs}, nil
		}
		return nil, fmt.Errorf("unknown job %q", o.job)
	}
	if o.now < db.Clock {
		return nil, errors.New("clock cannot move backwards")
	}
	result, err := db.change(o)
	if err != nil {
		return nil, err
	}
	db.Clock = o.now
	return result, save(path, db, o.pause, o.pauseSet)
}
