package main

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
)

var errNeedsExclusive = errors.New("store needs exclusive recovery")

type store struct {
	root        string
	manifest    manifest
	values      map[string]string
	activeBytes int64
}

func openStore(root string, exclusive bool) (*store, error) {
	s := &store{root: root, values: make(map[string]string)}
	err := s.loadManifest()
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, fmt.Errorf("read manifest: %w", err)
	}
	uninitialized := errors.Is(err, os.ErrNotExist)
	obsolete, err := s.garbage()
	if err != nil {
		return nil, fmt.Errorf("inspect store directory: %w", err)
	}
	if (uninitialized || len(obsolete) > 0) && !exclusive {
		return nil, errNeedsExclusive
	}
	if uninitialized {
		// Never create a WAL file until there is a durable empty manifest.
		// A missing manifest alongside WAL files is therefore corruption.
		for _, name := range obsolete {
			if hasSerial(name, segmentPrefix, "") {
				return nil, errors.New("manifest missing but WAL segments are present")
			}
		}
		// We may have raced another process's mkdir. Persist the store's
		// directory entry before the first manifest can become visible.
		if err := syncParent(root); err != nil {
			return nil, fmt.Errorf("sync store's parent: %w", err)
		}
		s.manifest = manifest{Version: manifestVersion, Segments: []segmentRef{}}
		staged, err := s.prepareManifest(s.manifest)
		if err != nil {
			return nil, err
		}
		if err := s.publishManifest(staged); err != nil {
			return nil, err
		}
	}
	for _, segment := range s.manifest.Segments {
		path := filepath.Join(root, segment.Name)
		end, short, err := readSegment(path, segment.SealedBytes, s.apply)
		if err != nil {
			return nil, fmt.Errorf("corrupt or unreadable WAL segment %s: %w", segment.Name, err)
		}
		if short {
			if segment.SealedBytes != activeSegment {
				return nil, fmt.Errorf("incomplete frame in sealed WAL segment %s", segment.Name)
			}
			if !exclusive {
				return nil, errNeedsExclusive
			}
			if err := truncateTail(path, end); err != nil {
				return nil, fmt.Errorf("repair WAL segment %s: %w", segment.Name, err)
			}
		}
		if segment.SealedBytes == activeSegment {
			s.activeBytes = end
		}
	}
	if err := s.reclaim(obsolete); err != nil {
		return nil, err
	}
	return s, nil
}

func (s *store) apply(r record) {
	if r.op == opDelete {
		delete(s.values, r.key)
	} else {
		s.values[r.key] = r.value
	}
}

func truncateTail(path string, size int64) error {
	f, err := os.OpenFile(path, os.O_WRONLY, 0)
	if err != nil {
		return err
	}
	if err := f.Truncate(size); err != nil {
		f.Close()
		return err
	}
	return syncAndClose(f)
}

func shouldRotate(activeBytes, frameBytes, limit int64) bool {
	return activeBytes > 0 && frameBytes > limit-activeBytes
}

func (s *store) append(r record, limit int64, pause debugPause) error {
	frame, err := encodeRecord(r)
	if err != nil {
		return err
	}
	segments := s.manifest.Segments
	if n := len(segments); n > 0 {
		active := filepath.Join(s.root, segments[n-1].Name)
		if !shouldRotate(s.activeBytes, int64(len(frame)), limit) {
			f, err := os.OpenFile(active, os.O_WRONLY|os.O_APPEND, 0)
			if err != nil {
				return fmt.Errorf("open active WAL: %w", err)
			}
			return appendFrame(f, frame, pause)
		}
		// A previously killed writer could have left a complete but not yet
		// synced record. Do not make it part of a sealed segment unsynced.
		f, err := os.OpenFile(active, os.O_WRONLY, 0)
		if err != nil {
			return fmt.Errorf("open WAL for sealing: %w", err)
		}
		if err := syncAndClose(f); err != nil {
			return fmt.Errorf("sync WAL for sealing: %w", err)
		}
		segments[n-1].SealedBytes = s.activeBytes
	}

	f, err := os.CreateTemp(s.root, segmentPrefix+"*")
	if err != nil {
		return fmt.Errorf("create WAL segment: %w", err)
	}
	if err := appendFrame(f, frame, pause); err != nil {
		return err
	}
	next := manifest{Version: manifestVersion, Segments: append(segments, segmentRef{filepath.Base(f.Name()), activeSegment})}
	staged, err := s.prepareManifest(next)
	if err != nil {
		return err
	}
	return s.publishManifest(staged)
}

// appendFrame owns f. On a failed append, a later exclusive open repairs an
// incomplete active tail or removes the unpublished segment.
func appendFrame(f *os.File, frame []byte, pause debugPause) error {
	if pause.stage == "append" {
		mid := headerBytes + (len(frame)-headerBytes)/2
		if _, err := f.Write(frame[:mid]); err != nil {
			f.Close()
			return fmt.Errorf("write partial WAL frame: %w", err)
		}
		if err := f.Sync(); err != nil {
			f.Close()
			return fmt.Errorf("sync partial WAL frame: %w", err)
		}
		pause.wait("append")
		frame = frame[mid:]
	}
	if _, err := f.Write(frame); err != nil {
		f.Close()
		return fmt.Errorf("append WAL frame: %w", err)
	}
	if err := syncAndClose(f); err != nil {
		return fmt.Errorf("sync WAL append: %w", err)
	}
	return nil
}
