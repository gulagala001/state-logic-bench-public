package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
)

type store struct {
	root     string
	limit    int64
	segments []string
	pause    func(string)
}

func openStore(root string, limit int64, pause func(string)) (*store, error) {
	s := &store{root: root, limit: limit, pause: pause}
	data, err := os.ReadFile(s.manifest())
	if errors.Is(err, os.ErrNotExist) {
		return s, nil
	}
	if err != nil {
		return nil, err
	}
	return s, json.Unmarshal(data, &s.segments)
}

func (s *store) manifest() string { return filepath.Join(s.root, "manifest.json") }

func (s *store) stageSegment() (*os.File, string, error) {
	f, err := os.CreateTemp(s.root, "segment-*")
	if err != nil {
		return nil, "", err
	}
	return f, filepath.Base(f.Name()), nil
}

func (s *store) save(segments []string) error {
	data, err := json.Marshal(segments)
	if err != nil {
		return err
	}
	return os.WriteFile(s.manifest(), data, 0600)
}

func (s *store) replay(forCompaction bool) (map[string]string, error) {
	values := make(map[string]string)
	for _, segment := range s.segments {
		err := readRecords(filepath.Join(s.root, segment), func(r record) {
			if !r.Deleted {
				values[r.Key] = r.Value
			} else if !forCompaction {
				delete(values, r.Key)
			}
		})
		if err != nil {
			return nil, fmt.Errorf("read segment: %w", err)
		}
	}
	return values, nil
}

func (s *store) compact() error {
	values, err := s.replay(true)
	if err != nil {
		return err
	}
	f, name, err := s.stageSegment()
	if err != nil {
		return err
	}
	keys := make([]string, 0, len(values))
	for key := range values {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		if _, err = f.Write(encode(record{Key: key, Value: values[key]})); err != nil {
			f.Close()
			return err
		}
	}
	s.pause("compact-data")
	if err := f.Close(); err != nil {
		return err
	}
	s.pause("compact-publish")
	if err := s.save([]string{name}); err != nil {
		return err
	}
	s.pause("compact-reclaim")
	for _, old := range s.segments {
		if err := os.Remove(filepath.Join(s.root, old)); err != nil {
			return err
		}
	}
	return nil
}
