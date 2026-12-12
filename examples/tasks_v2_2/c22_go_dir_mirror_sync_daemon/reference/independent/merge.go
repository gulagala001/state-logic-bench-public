package main

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
)

const scratchPrefix = ".mirror-publish-"

func ordered[V any](m map[string]V) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func merge(base manifest, views [2]view) (manifest, []conflict, bool, error) {
	next := manifest{base.Generation + 1, make(map[string]record, len(base.Entries))}
	keys := make(map[string]bool)
	// Reserve against inputs, including empty directories and old tombstones.
	// ASCII conflict names also avoid folded spellings of existing basenames.
	occupied := make(map[string]bool)
	for path, rec := range base.Entries {
		keys[path] = true
		next.Entries[path] = rec
		occupied[strings.ToLower(path)] = true
	}
	for _, v := range views {
		for path := range v.files {
			keys[path] = true
			occupied[strings.ToLower(path)] = true
		}
		for path := range v.dirs {
			occupied[strings.ToLower(path)] = true
		}
	}
	conflicts := make([]conflict, 0)
	changed := false
	for _, path := range ordered(keys) {
		old := base.Entries[path].Hash
		l, r := views[0].files[path], views[1].files[path]
		var wanted string
		switch {
		case l == r:
			wanted = l
		case l == old:
			wanted = r
		case r == old:
			wanted = l
		case l == "" || r == "":
			// Both departed from the baseline, but only one has bytes.
			wanted = l + r
			conflicts = append(conflicts, conflict{Path: path})
		default:
			wanted = l // the ordered left member wins at the original path
			var copyPath string
			for n := 0; ; n++ {
				id := digestBytes([]byte(fmt.Sprintf("%d\x00%d\x00%s\x00%s", next.Generation, n, path, r)))
				copyPath = filepath.Join(filepath.Dir(path), "mirror-conflict-"+id[:32])
				if !occupied[strings.ToLower(copyPath)] {
					break
				}
			}
			occupied[strings.ToLower(copyPath)] = true
			next.Entries[copyPath] = record{r, next.Generation}
			conflicts = append(conflicts, conflict{path, copyPath})
		}
		if wanted != old {
			next.Entries[path] = record{wanted, next.Generation}
			changed = true
		}
	}
	if !changed {
		return base, conflicts, false, nil
	}
	if next.Generation == 0 {
		return manifest{}, nil, false, errors.New("generation counter exhausted")
	}
	return next, conflicts, true, checkManifest(next)
}

func scratchName(views [2]view) (string, error) {
	occupied := map[string]bool{}
	for _, v := range views {
		for path := range v.files {
			occupied[strings.ToLower(filepath.Base(path))] = true
		}
		for path := range v.dirs {
			occupied[strings.ToLower(filepath.Base(path))] = true
		}
	}
	for {
		var random [16]byte
		if _, err := rand.Read(random[:]); err != nil {
			return "", err
		}
		candidate := scratchPrefix + hex.EncodeToString(random[:])
		if !occupied[candidate] {
			return candidate, nil
		}
	}
}

// Validate both layouts before preparing any transaction. A file blocking a
// needed directory (or vice versa) is not automatically replaced. This also
// rejects unexpected new names during recovery rather than deleting them.
func checkProjection(root directory, m manifest, v view) error {
	for path := range v.files {
		if _, ok := m.Entries[path]; !ok {
			return fmt.Errorf("unexpected file %q not in desired manifest", path)
		}
	}
	checkedMissing := make(map[string]bool)
	for path, r := range m.Entries {
		if r.Hash == "" {
			continue
		}
		if v.dirs[path] {
			return fmt.Errorf("incompatible file/directory at %q", path)
		}
		firstMissing := path
		for par := filepath.Dir(path); par != "."; par = filepath.Dir(par) {
			if _, found := v.files[par]; found {
				return fmt.Errorf("file %q blocks directory needed for %q", par, path)
			}
			if !v.dirs[par] {
				firstMissing = par
			}
		}
		if v.files[path] != "" || checkedMissing[firstMissing] {
			continue
		}
		// Ask the filesystem whether the first missing component really is
		// missing. For example, a byte-distinct spelling can resolve to an
		// existing name on a case- or normalization-insensitive filesystem.
		d, err := openParent(root, firstMissing, nil)
		if err == nil {
			err = requireLeaf(d, filepath.Base(firstMissing), false)
			d.Close()
		}
		if err != nil {
			return fmt.Errorf("cannot create %q: %w", firstMissing, err)
		}
		checkedMissing[firstMissing] = true
	}
	return nil
}

func matches(m manifest, v view) bool {
	count := 0
	for path, r := range m.Entries {
		if r.Hash != v.files[path] {
			return false
		}
		if r.Hash != "" {
			count++
		}
	}
	return count == len(v.files) && len(v.scratch) == 0
}

func (s store) publish(d directory, name, scratch, hash string, existed bool) error {
	obj, err := s.objects.regular(hash)
	if err != nil {
		return err
	}
	defer obj.Close()
	if err := d.enter(); err != nil {
		return err
	}
	fd, err := syscall.Open(scratch, syscall.O_WRONLY|syscall.O_CREAT|syscall.O_EXCL|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0o666)
	if err != nil {
		return fmt.Errorf("create publish scratch: %w", err)
	}
	f := os.NewFile(uintptr(fd), scratch)
	defer func() { _ = unlinkLeaf(d, scratch) }()
	err = copyChecked(f, obj, hash)
	if err == nil {
		err = f.Sync()
	}
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	if err := requireLeaf(d, name, existed); err != nil {
		return err
	}
	if existed {
		if err := os.Rename(scratch, name); err != nil {
			return err
		}
	} else {
		// A creation must never replace another directory entry. Both names
		// are in the same directory, so link provides atomic no-clobber publish.
		if err := os.Link(scratch, name); err != nil {
			return err
		}
		if err := syscall.Unlink(scratch); err != nil {
			return err
		}
	}
	return d.Sync()
}

func (s store) materialize(root directory, v *view, p *prepared, onPublish func()) error {
	for _, rel := range v.scratch {
		d, err := openParent(root, rel, nil)
		if err != nil {
			return err
		}
		err = unlinkLeaf(d, filepath.Base(rel))
		d.Close()
		if err != nil {
			return fmt.Errorf("remove stale publish scratch %q: %w", rel, err)
		}
	}
	v.scratch = nil
	for _, path := range ordered(p.Desired.Entries) {
		want, have := p.Desired.Entries[path].Hash, v.files[path]
		if want == have {
			continue
		}
		var mkdir *view
		if want != "" {
			mkdir = v
		}
		d, err := openParent(root, path, mkdir)
		if err != nil {
			return err
		}
		name := filepath.Base(path)
		if want == "" {
			if err = requireLeaf(d, name, true); err == nil {
				err = unlinkLeaf(d, name)
			}
		} else {
			err = s.publish(d, name, p.Scratch, want, have != "")
		}
		d.Close()
		if err != nil {
			return fmt.Errorf("publish %q: %w", path, err)
		}
		onPublish()
	}
	return nil
}

func syncDirectories(root directory, known view) error {
	// A process can die after rename/unlink but before fsync. On retry the
	// desired file diff may be empty; ensure those visible names are persisted
	// before acknowledging the prepared manifest, including deletions.
	paths := ordered(known.dirs)
	for i := len(paths) - 1; i >= 0; i-- {
		rel := paths[i]
		d, err := openParent(root, filepath.Join(rel, "unused"), nil)
		if err == nil {
			err = d.Sync()
			d.Close()
		}
		if err != nil && !errors.Is(err, fs.ErrNotExist) {
			return fmt.Errorf("sync directory %q: %w", rel, err)
		}
	}
	return nil
}
