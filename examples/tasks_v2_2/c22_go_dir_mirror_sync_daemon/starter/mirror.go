package main

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"time"
)

type conflict struct {
	Path string `json:"path"`
	Copy string `json:"copy,omitempty"`
}

type file struct {
	data []byte
	hash string
}

type tree struct {
	files map[string]file
	dirs  map[string]bool
}

func realDirectories(paths ...string) ([]string, error) {
	var roots []string
	var infos []os.FileInfo
	for _, path := range paths {
		info, err := os.Lstat(filepath.Clean(path))
		if err != nil {
			return nil, err
		}
		if !info.IsDir() {
			return nil, fmt.Errorf("not a real directory: %s", path)
		}
		root, err := filepath.EvalSymlinks(path)
		if err != nil {
			return nil, err
		}
		root, err = filepath.Abs(root)
		if err != nil {
			return nil, err
		}
		roots = append(roots, root)
		infos = append(infos, info)
	}
	for i, root := range roots {
		for current := root; ; current = filepath.Dir(current) {
			info, err := os.Stat(current)
			if err != nil {
				return nil, err
			}
			for j, other := range infos {
				if j != i && os.SameFile(info, other) {
					return nil, fmt.Errorf("directories overlap: %s and %s", root, roots[j])
				}
			}
			if filepath.Dir(current) == current {
				break
			}
		}
	}
	return roots, nil
}

func scan(root string) (tree, error) {
	t := tree{files: make(map[string]file), dirs: make(map[string]bool)}
	err := filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		name, err := filepath.Rel(root, path)
		if err != nil {
			return err
		}
		if entry.IsDir() {
			t.dirs[name] = true
			return nil
		}
		if !entry.Type().IsRegular() {
			return fmt.Errorf("refusing symlink or special file: %s", path)
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		digest := sha256.Sum256(data)
		t.files[name] = file{data: data, hash: hex.EncodeToString(digest[:])}
		return nil
	})
	return t, err
}

func (t tree) matches(hashes map[string]string) bool {
	if len(t.files) != len(hashes) {
		return false
	}
	for name, f := range t.files {
		if f.hash != hashes[name] {
			return false
		}
	}
	return true
}

func mirror(left, right string, l, r tree, before map[string]string, pause time.Duration) (map[string]string, error) {
	names := make([]string, 0, len(l.files)+len(r.files))
	for name := range l.files {
		if r.dirs[name] {
			return nil, fmt.Errorf("file blocks directory at %q", name)
		}
		names = append(names, name)
	}
	for name := range r.files {
		if l.dirs[name] {
			return nil, fmt.Errorf("file blocks directory at %q", name)
		}
		if _, exists := l.files[name]; !exists {
			names = append(names, name)
		}
	}
	sort.Strings(names)
	result := make(map[string]string, len(names))
	firstWrite := pause
	for _, name := range names {
		a, hasLeft := l.files[name]
		b, hasRight := r.files[name]
		winner, dest := a, right
		// Use whichever copy exists. For two edits, prefer the left copy.
		if !hasLeft || (hasRight && a.hash == before[name]) {
			winner, dest = b, left
		}
		if a.hash != b.hash {
			if err := copyFile(filepath.Join(dest, name), winner.data, firstWrite); err != nil {
				return nil, err
			}
			firstWrite = 0
		}
		result[name] = winner.hash
	}
	return result, nil
}

// The prototype streams directly into the live destination.
func copyFile(path string, data []byte, pause time.Duration) error {
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		return err
	}
	f, err := os.Create(path)
	if err != nil {
		return err
	}
	prefix := 0
	if pause > 0 {
		prefix = len(data) / 2
		if _, err := f.Write(data[:prefix]); err != nil {
			f.Close()
			return err
		}
		// Stderr is unbuffered; the operator can observe this even via a pipe.
		fmt.Fprint(os.Stderr, "mirror-sync: write paused\n")
		time.Sleep(pause)
	}
	_, writeErr := f.Write(data[prefix:])
	closeErr := f.Close()
	if writeErr != nil {
		return writeErr
	}
	if closeErr != nil {
		return closeErr
	}
	if pause > 0 {
		fmt.Fprint(os.Stderr, "mirror-sync: publish paused\n")
		time.Sleep(pause)
	}
	return nil
}
