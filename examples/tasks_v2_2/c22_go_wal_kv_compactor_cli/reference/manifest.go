package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
)

const (
	manifestName    = "manifest.json"
	manifestVersion = 1
	activeSegment   = -1
	segmentPrefix   = "wal-segment-"
	pendingPrefix   = "manifest-pending-"
	pendingSuffix   = ".tmp"
)

type segmentRef struct {
	Name string `json:"name"`
	// Only the final segment is active. Sealed sizes detect truncations
	// even when the missing suffix consists entirely of complete frames.
	SealedBytes int64 `json:"sealed_bytes"`
}

type manifest struct {
	Version  int          `json:"version"`
	Segments []segmentRef `json:"segments"`
}

func (s *store) loadManifest() error {
	name := filepath.Join(s.root, manifestName)
	info, err := os.Lstat(name)
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() {
		return errors.New("manifest is not a regular file")
	}
	data, err := os.ReadFile(name)
	if err != nil {
		return err
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&s.manifest); err != nil {
		return err
	}
	if err := decoder.Decode(new(any)); err != io.EOF {
		return errors.New("extra data after manifest")
	}
	if s.manifest.Version != manifestVersion || s.manifest.Segments == nil {
		return errors.New("invalid manifest version or segment list")
	}
	seen := make(map[string]bool)
	for i, segment := range s.manifest.Segments {
		if !hasSerial(segment.Name, segmentPrefix, "") || seen[segment.Name] {
			return fmt.Errorf("invalid or duplicate segment name %q", segment.Name)
		}
		if i == len(s.manifest.Segments)-1 {
			if segment.SealedBytes != activeSegment {
				return errors.New("manifest does not end with an active segment")
			}
		} else if segment.SealedBytes <= 0 {
			return fmt.Errorf("invalid sealed size for %q", segment.Name)
		}
		seen[segment.Name] = true
	}
	return nil
}

func hasSerial(name, prefix, suffix string) bool {
	middle, ok := strings.CutPrefix(name, prefix)
	if !ok {
		return false
	}
	middle, ok = strings.CutSuffix(middle, suffix)
	if !ok || middle == "" {
		return false
	}
	for _, c := range middle {
		if c < '0' || c > '9' {
			return false
		}
	}
	return true
}

func (s *store) prepareManifest(next manifest) (string, error) {
	f, err := os.CreateTemp(s.root, pendingPrefix+"*"+pendingSuffix)
	if err != nil {
		return "", fmt.Errorf("create staged manifest: %w", err)
	}
	if err := json.NewEncoder(f).Encode(next); err != nil {
		f.Close()
		return "", fmt.Errorf("write staged manifest: %w", err)
	}
	if err := syncAndClose(f); err != nil {
		return "", fmt.Errorf("sync staged manifest: %w", err)
	}
	// Sync directory entries for replacement segments before the manifest
	// can reference them, including if killed immediately after rename.
	if err := syncDir(s.root); err != nil {
		return "", fmt.Errorf("sync staged directory entries: %w", err)
	}
	return f.Name(), nil
}

func (s *store) publishManifest(staged string) error {
	if err := os.Rename(staged, filepath.Join(s.root, manifestName)); err != nil {
		return fmt.Errorf("publish manifest: %w", err)
	}
	if err := syncDir(s.root); err != nil {
		return fmt.Errorf("sync published manifest: %w", err)
	}
	return nil
}

func (s *store) garbage() ([]string, error) {
	live := make(map[string]bool, len(s.manifest.Segments))
	for _, segment := range s.manifest.Segments {
		live[segment.Name] = true
	}
	entries, err := os.ReadDir(s.root)
	if err != nil {
		return nil, err
	}
	var obsolete []string
	for _, entry := range entries {
		name := entry.Name()
		if !live[name] && (hasSerial(name, segmentPrefix, "") || hasSerial(name, pendingPrefix, pendingSuffix)) {
			obsolete = append(obsolete, name)
		}
	}
	return obsolete, nil
}

func (s *store) reclaim(obsolete []string) error {
	if len(obsolete) == 0 {
		return nil
	}
	// On restart, a rename observed in the filesystem may not yet have
	// been synced by its owner. Make that switch durable before unlinking.
	if err := syncDir(s.root); err != nil {
		return fmt.Errorf("sync manifest before reclaim: %w", err)
	}
	for _, name := range obsolete {
		if err := os.Remove(filepath.Join(s.root, name)); err != nil {
			return fmt.Errorf("reclaim %s: %w", name, err)
		}
	}
	if err := syncDir(s.root); err != nil {
		return fmt.Errorf("sync reclaimed directory: %w", err)
	}
	return nil
}
