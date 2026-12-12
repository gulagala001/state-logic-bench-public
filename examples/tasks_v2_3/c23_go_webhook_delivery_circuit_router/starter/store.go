package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sync"
)

type snapshot struct {
	Endpoints map[string]endpoint `json:"endpoints"`
	Events    map[string]event    `json:"events"`
}

// Serve and workers read the same single-host state file. The prototype's
// mutex only serializes writes within one process.
type store struct {
	path string
	mu   sync.Mutex
}

func openStore(dir string) (*store, error) {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	return &store{path: filepath.Join(dir, "router.json")}, nil
}

func (s *store) read() (*snapshot, error) {
	state := &snapshot{Endpoints: make(map[string]endpoint), Events: make(map[string]event)}
	data, err := os.ReadFile(s.path)
	if errors.Is(err, os.ErrNotExist) {
		return state, nil
	}
	if err != nil {
		return nil, err
	}
	if err := json.Unmarshal(data, state); err != nil {
		return nil, fmt.Errorf("read router state: %w", err)
	}
	return state, nil
}

func (s *store) update(change func(*snapshot) (bool, error)) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	state, err := s.read()
	if err != nil {
		return err
	}
	changed, err := change(state)
	if err != nil || !changed {
		return err
	}
	file, err := os.CreateTemp(filepath.Dir(s.path), "router-*.json")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	if err := errors.Join(json.NewEncoder(file).Encode(state), file.Close()); err != nil {
		return err
	}
	return os.Rename(file.Name(), s.path)
}
