package main

import (
	"fmt"
	"os"
	"path/filepath"
	"slices"
)

func (s *store) compact(pause debugPause) error {
	// The replayed map has exactly one value per live key. Deleted keys
	// (including keys that never existed) have already been removed.
	keys := make([]string, 0, len(s.values))
	for key := range s.values {
		keys = append(keys, key)
	}
	slices.Sort(keys)
	f, err := os.CreateTemp(s.root, segmentPrefix+"*")
	if err != nil {
		return fmt.Errorf("create compacted WAL: %w", err)
	}
	name := filepath.Base(f.Name())
	for i, key := range keys {
		frame, err := encodeRecord(record{op: opPut, key: key, value: s.values[key]})
		if err != nil {
			f.Close()
			return err
		}
		if _, err := f.Write(frame); err != nil {
			f.Close()
			return fmt.Errorf("write compacted WAL: %w", err)
		}
		if i == 0 {
			pause.wait("compact-data")
		}
	}
	if len(keys) == 0 {
		// Even an empty compaction has a staged data phase; its zero-byte
		// scratch segment will not be referenced by the new manifest.
		pause.wait("compact-data")
	}
	if err := syncAndClose(f); err != nil {
		return fmt.Errorf("sync compacted WAL: %w", err)
	}

	obsolete := make([]string, 0, len(s.manifest.Segments)+1)
	for _, segment := range s.manifest.Segments {
		obsolete = append(obsolete, segment.Name)
	}
	next := manifest{Version: manifestVersion, Segments: []segmentRef{}}
	if len(keys) == 0 {
		obsolete = append(obsolete, name)
	} else {
		next.Segments = append(next.Segments, segmentRef{name, activeSegment})
	}
	staged, err := s.prepareManifest(next)
	if err != nil {
		return err
	}
	pause.wait("compact-publish")
	if err := s.publishManifest(staged); err != nil {
		return err
	}
	pause.wait("compact-reclaim")
	return s.reclaim(obsolete)
}
