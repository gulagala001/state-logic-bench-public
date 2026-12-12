package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
)

type record struct {
	Key     string `json:"key"`
	Value   string `json:"value,omitempty"`
	Deleted bool   `json:"deleted,omitempty"`
}

func encode(r record) []byte {
	line, _ := json.Marshal(r)
	return append(line, '\n')
}

func readRecords(path string, visit func(record)) error {
	data, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	for _, line := range bytes.Split(bytes.TrimSuffix(data, []byte{'\n'}), []byte{'\n'}) {
		if len(line) == 0 {
			continue
		}
		var r record
		if err := json.Unmarshal(line, &r); err != nil {
			return err
		}
		visit(r)
	}
	return nil
}

func (s *store) append(r record) error {
	line := encode(r)
	var f *os.File
	var err error
	if n := len(s.segments); n != 0 {
		path := filepath.Join(s.root, s.segments[n-1])
		st, statErr := os.Stat(path)
		if statErr != nil {
			return statErr
		}
		if st.Size() == 0 || st.Size()+int64(len(line)) <= s.limit {
			f, err = os.OpenFile(path, os.O_WRONLY|os.O_APPEND, 0600)
			if err != nil {
				return err
			}
		}
	}
	if f == nil {
		var name string
		f, name, err = s.stageSegment()
		if err != nil {
			return err
		}
		if err := s.save(append(s.segments, name)); err != nil {
			f.Close()
			return err
		}
	}
	defer f.Close()
	mid := len(line) / 2
	if _, err := f.Write(line[:mid]); err != nil {
		return err
	}
	s.pause("append")
	_, err = f.Write(line[mid:])
	return err
}
