package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
)

type storedJob struct {
	Job        job   `json:"job"`
	ValidUntil int64 `json:"valid_until"`
}

// A single controller owns this file. Callers serialize access.
type jobStore struct {
	path string
	jobs []storedJob
}

func openJobStore(dir string) (*jobStore, error) {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	s := &jobStore{path: filepath.Join(dir, "jobs.json")}
	b, err := os.ReadFile(s.path)
	if errors.Is(err, os.ErrNotExist) {
		return s, nil
	}
	if err != nil {
		return nil, err
	}
	if err := json.Unmarshal(b, &s.jobs); err != nil {
		return nil, fmt.Errorf("read job state: %w", err)
	}
	return s, nil
}

func (s *jobStore) find(id string) (int, bool) {
	for i := range s.jobs {
		if s.jobs[i].Job.ID == id {
			return i, true
		}
	}
	return 0, false
}

// The prototype rewrites the file on each change.
func (s *jobStore) save(i int, row storedJob) error {
	next := slices.Clone(s.jobs)
	if i == len(next) {
		next = append(next, row)
	} else {
		next[i] = row
	}
	data, err := json.Marshal(next)
	if err != nil {
		return err
	}
	if err := os.WriteFile(s.path, data, 0600); err != nil {
		return err
	}
	s.jobs = next
	return nil
}
