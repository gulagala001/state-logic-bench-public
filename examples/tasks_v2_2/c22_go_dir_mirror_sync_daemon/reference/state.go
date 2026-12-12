package main

import (
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"strings"
	"syscall"
)

const (
	stateFile = "snapshot.json"
	planFile  = "pending.json"
	stageDir  = "payloads"
)

type version struct {
	SHA256     string `json:"sha256,omitempty"`
	Tombstone  bool   `json:"tombstone,omitempty"`
	Generation uint64 `json:"generation"`
}

type snapshot struct {
	Roots      [2]string          `json:"roots"`
	Generation uint64             `json:"generation"`
	Entries    map[string]version `json:"entries"`
}

type operation struct {
	Side int    `json:"side"`
	Path string `json:"path"`
	Old  string `json:"old,omitempty"`
	Put  string `json:"put,omitempty"`
}

type transaction struct {
	Token     string      `json:"token"`
	Base      uint64      `json:"base"`
	Next      snapshot    `json:"next"`
	Ops       []operation `json:"operations"`
	Conflicts []conflict  `json:"conflicts"`
}

func hexOf(text string, size int) bool {
	if len(text) != size || strings.ToLower(text) != text {
		return false
	}
	_, err := hex.DecodeString(text)
	return err == nil
}

func (p *pair) validate(s *snapshot) error {
	if s.Roots != p.paths {
		return fmt.Errorf("metadata belongs to another pair of directories")
	}
	if s.Entries == nil {
		return fmt.Errorf("missing snapshot entries")
	}
	for name, v := range s.Entries {
		if !validPath(name) || v.Generation == 0 || v.Generation > s.Generation ||
			(v.Tombstone && v.SHA256 != "") || (!v.Tombstone && !hexOf(v.SHA256, 64)) {
			return fmt.Errorf("invalid snapshot entry for %q", name)
		}
		if !v.Tombstone {
			for d := path.Dir(name); d != "."; d = path.Dir(d) {
				if s.Entries[d].SHA256 != "" {
					return fmt.Errorf("snapshot has incompatible file paths %q and %q", d, name)
				}
			}
		}
	}
	return nil
}

func (p *pair) validatePlan(t *transaction, base *snapshot) error {
	if err := p.validate(&t.Next); err != nil {
		return err
	}
	if base == nil || !hexOf(t.Token, 32) || t.Next.Generation == 0 || t.Next.Generation-1 != t.Base ||
		(base.Generation != t.Base && base.Generation != t.Next.Generation) {
		return fmt.Errorf("invalid pending transaction generation")
	}
	seen := map[[2]string]bool{}
	for _, op := range t.Ops {
		key := [2]string{fmt.Sprint(op.Side), op.Path}
		entry, exists := t.Next.Entries[op.Path]
		if op.Side < 0 || op.Side > 1 || !exists || !validPath(op.Path) || op.Put != entry.SHA256 ||
			(op.Old != "" && !hexOf(op.Old, 64)) || op.Put == op.Old || seen[key] {
			return fmt.Errorf("invalid pending operation at %q", op.Path)
		}
		seen[key] = true
	}
	for _, c := range t.Conflicts {
		_, exists := t.Next.Entries[c.Path]
		if !exists || !validPath(c.Path) || (c.Copy != "" && t.Next.Entries[c.Copy].SHA256 == "") {
			return fmt.Errorf("invalid pending conflict at %q", c.Path)
		}
	}
	return nil
}

func readJSON(dir *os.File, filename string, v any) (bool, error) {
	f, err := regular(dir, filename, syscall.O_RDONLY, 0)
	if errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	defer f.Close()
	dec := json.NewDecoder(f)
	dec.DisallowUnknownFields()
	if err := dec.Decode(v); err != nil {
		return false, fmt.Errorf("read %s: %w", filename, err)
	}
	if err := dec.Decode(new(any)); err != io.EOF {
		return false, fmt.Errorf("trailing data in %s", filename)
	}
	return true, nil
}

func (p *pair) load() (*snapshot, *transaction, error) {
	var base *snapshot
	var pending *transaction
	hasBase, err := readJSON(p.meta, stateFile, &base)
	if err != nil {
		return nil, nil, err
	}
	if hasBase {
		if base == nil {
			return nil, nil, fmt.Errorf("missing committed snapshot")
		}
		if err := p.validate(base); err != nil {
			return nil, nil, err
		}
	}
	hasPlan, err := readJSON(p.meta, planFile, &pending)
	if err != nil {
		return nil, nil, err
	}
	if hasPlan {
		if pending == nil {
			return nil, nil, fmt.Errorf("missing pending transaction")
		}
		if err := p.validatePlan(pending, base); err != nil {
			return nil, nil, err
		}
	}
	return base, pending, nil
}

func (p *pair) save(s *snapshot) error {
	return writeAtomic(p.meta, stateFile, stateFile+".next", 0600, func(w io.Writer) error {
		return json.NewEncoder(w).Encode(s)
	})
}

func (p *pair) savePlan(t *transaction) error {
	return writeAtomic(p.meta, planFile, planFile+".next", 0600, func(w io.Writer) error {
		if err := json.NewEncoder(w).Encode(t); err != nil {
			return err
		}
		p.pauseAt("write")
		return nil
	})
}

func (p *pair) stage(create bool) (*os.File, error) {
	if create {
		if err := mkdirAt(int(p.meta.Fd()), stageDir, 0700); err != nil && !errors.Is(err, fs.ErrExist) {
			return nil, err
		}
		if err := p.meta.Sync(); err != nil {
			return nil, err
		}
	}
	return child(p.meta, stageDir, dirFlags, 0)
}

func (p *pair) sweep() error {
	// The caller owns the lock and no pending plan needs these payloads.
	if err := unlink(p.meta, planFile+".next"); err != nil {
		return err
	}
	if err := unlink(p.meta, stateFile+".next"); err != nil {
		return err
	}
	d, err := p.stage(false)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	defer d.Close()
	entries, err := d.ReadDir(-1)
	if err != nil {
		return err
	}
	for _, e := range entries {
		if hexOf(strings.TrimSuffix(e.Name(), ".next"), 64) {
			if err := unlinkAt(int(d.Fd()), e.Name()); err != nil {
				return err
			}
		}
	}
	return d.Sync()
}
