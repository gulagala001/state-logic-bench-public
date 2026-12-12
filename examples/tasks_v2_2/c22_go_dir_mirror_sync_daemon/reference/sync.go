package main

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"os"
	"path"
	"slices"
	"strconv"
	"strings"
	"syscall"
)

func (p *pair) scan() ([2]contents, error) {
	var views [2]contents
	for i, root := range p.roots {
		v, err := scan(root)
		if err != nil {
			return views, err
		}
		views[i] = v
	}
	return views, nil
}

func matches(views [2]contents, s *snapshot) bool {
	for _, view := range views {
		for name, v := range s.Entries {
			if view.files[name] != v.SHA256 {
				return false
			}
		}
		for name, hash := range view.files {
			if s.Entries[name].SHA256 != hash {
				return false
			}
		}
	}
	return true
}

type source struct {
	side int
	name string
}

func conflictName(name, hash string, used map[string]bool) string {
	prefix := path.Join(path.Dir(name), ".mirror-conflict-"+hash[:16])
	for i := 0; ; i++ {
		candidate := prefix
		if i != 0 {
			candidate += "-" + strconv.Itoa(i)
		}
		if !used[strings.ToLower(candidate)] {
			return candidate
		}
	}
}

func plan(base *snapshot, views [2]contents) (*transaction, map[string]source, error) {
	var nonce [16]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return nil, nil, err
	}
	t := &transaction{
		Token: hex.EncodeToString(nonce[:]), Base: base.Generation,
		Next:      snapshot{Roots: base.Roots, Generation: base.Generation + 1, Entries: maps.Clone(base.Entries)},
		Conflicts: []conflict{},
	}
	if t.Next.Generation == 0 {
		return nil, nil, fmt.Errorf("snapshot generation exhausted")
	}
	names := map[string]bool{}
	used := map[string]bool{}
	sources := map[string]source{}
	for name := range base.Entries {
		names[name] = true
		used[strings.ToLower(name)] = true
	}
	for i, view := range views {
		for name, hash := range view.files {
			names[name] = true
			used[strings.ToLower(name)] = true
			sources[hash] = source{i, name}
		}
		for name := range view.dirs {
			used[strings.ToLower(name)] = true
		}
	}
	sorted := make([]string, 0, len(names))
	for name := range names {
		sorted = append(sorted, name)
	}
	slices.Sort(sorted)
	set := func(name, hash string) {
		if base.Entries[name].SHA256 != hash {
			t.Next.Entries[name] = version{hash, hash == "", t.Next.Generation}
		}
		for i, view := range views {
			if old := view.files[name]; old != hash {
				t.Ops = append(t.Ops, operation{i, name, old, hash})
			}
		}
	}
	for _, name := range sorted {
		l, r, old := views[0].files[name], views[1].files[name], base.Entries[name].SHA256
		switch {
		case l == r:
			set(name, l)
		case l == old:
			set(name, r)
		case r == old:
			set(name, l)
		default:
			c := conflict{Path: name}
			switch {
			case l == "":
				set(name, r)
			case r == "":
				set(name, l)
			default:
				c.Copy = conflictName(name, r, used)
				used[strings.ToLower(c.Copy)] = true
				set(name, l)
				set(c.Copy, r)
			}
			t.Conflicts = append(t.Conflicts, c)
		}
	}
	// Fail before publishing any file if applying the plan would have to
	// remove a directory or silently replace some other live path.
	for name, v := range t.Next.Entries {
		if v.Tombstone {
			continue
		}
		for _, view := range views {
			if view.dirs[name] {
				return nil, nil, fmt.Errorf("file/directory collision at %s", name)
			}
			for d := path.Dir(name); d != "."; d = path.Dir(d) {
				if view.files[d] != "" {
					return nil, nil, fmt.Errorf("file blocks directory %s", d)
				}
			}
		}
	}
	return t, sources, nil
}

// A spelling can resolve to a different directory entry on filesystems that
// fold case or normalize Unicode. Don't publish a plan that would clobber
// such an entry (even if it happens to contain the same digest).
func (p *pair) checkDestinations(t *transaction) error {
	for _, op := range t.Ops {
		if op.Old != "" {
			continue
		}
		f, err := fileAt(p.roots[op.Side], op.Path)
		if f != nil {
			f.Close()
		}
		if err == nil {
			return fmt.Errorf("incompatible filesystem spelling at %q", op.Path)
		}
		if !errors.Is(err, fs.ErrNotExist) {
			return err
		}
	}
	return nil
}

func (p *pair) prepare(t *transaction, sources map[string]source) error {
	if len(t.Ops) == 0 {
		return nil
	}
	dir, err := p.stage(true)
	if err != nil {
		return err
	}
	defer dir.Close()
	staged := map[string]bool{}
	for _, op := range t.Ops {
		if op.Put == "" || staged[op.Put] {
			continue
		}
		src := sources[op.Put]
		if err := func() error {
			in, err := fileAt(p.roots[src.side], src.name)
			if err != nil {
				return err
			}
			defer in.Close()
			return writeAtomic(dir, op.Put, op.Put+".next", 0600, func(out io.Writer) error {
				return copyChecked(out, in, op.Put)
			})
		}(); err != nil {
			return err
		}
		staged[op.Put] = true
	}
	// Persist the plan and all the bytes it needs before any visible rename,
	// even if a later action would overwrite the only original of a payload.
	return p.savePlan(t)
}

func (p *pair) apply(dir *os.File, t *transaction, op operation) (bool, error) {
	dest, leaf, err := parent(p.roots[op.Side], op.Path, op.Put != "")
	if errors.Is(err, fs.ErrNotExist) && op.Put == "" {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	defer dest.Close()
	var here string
	f, err := regular(dest, leaf, syscall.O_RDONLY, 0)
	if err == nil {
		here, err = digest(f)
		f.Close()
		if err != nil {
			return false, err
		}
	} else if !errors.Is(err, fs.ErrNotExist) {
		return false, err
	}
	if here == op.Put {
		return false, dest.Sync()
	} // already published by interrupted sync
	if here != op.Old {
		return false, fmt.Errorf("%s was edited while a sync was pending", op.Path)
	}
	if op.Put == "" {
		return true, unlink(dest, leaf)
	}
	in, err := regular(dir, op.Put, syscall.O_RDONLY, 0)
	if err != nil {
		return false, err
	}
	defer in.Close()
	scratch := ".mirror-stage-" + t.Token
	if scratch == leaf {
		return false, fmt.Errorf("staging name collision at %s", op.Path)
	}
	return true, writeAtomic(dest, leaf, scratch, 0644, func(out io.Writer) error {
		return copyChecked(out, in, op.Put)
	})
}

func (p *pair) finish(base *snapshot, t *transaction, debug bool) error {
	if base.Generation < t.Next.Generation {
		if len(t.Ops) > 0 {
			dir, err := p.stage(false)
			if err != nil {
				return err
			}
			defer dir.Close()
			for _, op := range t.Ops {
				changed, err := p.apply(dir, t, op)
				if err != nil {
					return fmt.Errorf("publish %q: %w", op.Path, err)
				}
				if changed && debug {
					p.pauseAt("publish")
					debug = false
				}
			}
		}
		views, err := p.scan()
		if err != nil {
			return err
		}
		if !matches(views, &t.Next) {
			return fmt.Errorf("trees changed during sync or have incompatible paths")
		}
		for name, v := range t.Next.Entries {
			if v.Generation != t.Next.Generation {
				continue
			}
			for _, root := range p.roots {
				if v.Tombstone {
					if err := syncAncestry(root, path.Dir(name)); err != nil {
						return err
					}
				} else if err := persistFile(root, name); err != nil {
					return err
				}
			}
		}
		if err := p.save(&t.Next); err != nil {
			return err
		}
	}
	// A killed process may have renamed the new snapshot without syncing
	// its directory yet. Make that rename durable before dropping its redo.
	if err := p.meta.Sync(); err != nil {
		return err
	}
	if err := unlink(p.meta, planFile); err != nil {
		return err
	}
	return p.sweep()
}

func (p *pair) sync(base *snapshot, pending *transaction) ([]conflict, error) {
	reported := []conflict{}
	if pending != nil {
		if err := p.finish(base, pending, false); err != nil {
			return nil, err
		}
		reported = append(reported, pending.Conflicts...)
		base = &pending.Next
	} else if err := p.sweep(); err != nil {
		return nil, err
	}
	views, err := p.scan()
	if err != nil {
		return nil, err
	}
	if matches(views, base) {
		return reported, nil
	}
	t, sources, err := plan(base, views)
	if err != nil {
		return nil, err
	}
	if err := p.validate(&t.Next); err != nil {
		return nil, err
	}
	if err := p.checkDestinations(t); err != nil {
		return nil, err
	}
	if err := p.prepare(t, sources); err != nil {
		return nil, err
	}
	if err := p.finish(base, t, true); err != nil {
		return nil, err
	}
	return append(reported, t.Conflicts...), nil
}
