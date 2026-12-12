package main

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"unicode/utf8"
)

// This CLI performs filesystem work serially. On Go 1.22, the public syscall
// package on macOS lacks the *at family. We anchor each single-component
// operation by fchdir to an already-open directory instead. No other goroutine
// performs cwd-dependent I/O, and CLI paths become absolute before any chdir.
// Never resolve a joined payload path or reopen a parent by absolute name.
type directory struct{ *os.File }

func (d directory) enter() error { return syscall.Fchdir(int(d.Fd())) }

func openDir(name string) (directory, error) {
	fd, err := syscall.Open(name, syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
	if err != nil {
		return directory{}, &fs.PathError{Op: "open directory", Path: name, Err: err}
	}
	return directory{os.NewFile(uintptr(fd), name)}, nil
}

func (d directory) sub(name string) (directory, error) {
	if err := d.enter(); err != nil {
		return directory{}, err
	}
	return openDir(name)
}

type identity struct {
	Device uint64 `json:"device"`
	Inode  uint64 `json:"inode"`
}

func (d directory) identity() (identity, error) {
	var st syscall.Stat_t
	if err := syscall.Fstat(int(d.Fd()), &st); err != nil {
		return identity{}, err
	}
	return identity{uint64(st.Dev), uint64(st.Ino)}, nil
}

type anchor struct {
	directory
	id   identity
	line map[identity]bool
}

func openAnchor(abs string) (anchor, error) {
	// Resolve CLI ancestors (including platform aliases like macOS /var),
	// but not the root leaf. Open even the resolved ancestors with NOFOLLOW.
	parent, err := filepath.EvalSymlinks(filepath.Dir(abs))
	if err != nil {
		return anchor{}, err
	}
	resolved := filepath.Join(parent, filepath.Base(abs))
	d, err := openDir("/")
	if err != nil {
		return anchor{}, err
	}
	line := map[identity]bool{}
	id, err := d.identity()
	if err != nil {
		d.Close()
		return anchor{}, err
	}
	line[id] = true
	if resolved != "/" {
		for _, name := range strings.Split(strings.TrimPrefix(resolved, "/"), "/") {
			next, err := d.sub(name)
			d.Close()
			if err != nil {
				return anchor{}, err
			}
			d = next
			id, err = d.identity()
			if err != nil {
				d.Close()
				return anchor{}, err
			}
			line[id] = true
		}
	}
	return anchor{d, id, line}, nil
}

func (d directory) regular(name string) (*os.File, error) {
	if err := d.enter(); err != nil {
		return nil, err
	}
	before, err := os.Lstat(name)
	if err != nil {
		return nil, err
	}
	if !before.Mode().IsRegular() {
		return nil, fmt.Errorf("%q is not a regular file (mode %s)", name, before.Mode())
	}
	fd, err := syscall.Open(name, syscall.O_RDONLY|syscall.O_NONBLOCK|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil, &fs.PathError{Op: "open regular file", Path: name, Err: err}
	}
	f := os.NewFile(uintptr(fd), name)
	after, err := f.Stat()
	if err != nil || !after.Mode().IsRegular() || !os.SameFile(before, after) {
		f.Close()
		if err != nil {
			return nil, err
		}
		return nil, fmt.Errorf("%q changed while opening", name)
	}
	return f, nil
}

func fileDigest(f *os.File) (string, error) {
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func digestBytes(b []byte) string {
	h := sha256.Sum256(b)
	return hex.EncodeToString(h[:])
}

func validPath(rel string) bool {
	return rel != "." && utf8.ValidString(rel) && !strings.ContainsRune(rel, 0) &&
		filepath.IsLocal(rel) && filepath.Clean(rel) == rel
}

type view struct {
	files   map[string]string
	dirs    map[string]bool
	scratch []string
}

func inspect(root directory, pending *prepared) (view, error) {
	v := view{files: map[string]string{}, dirs: map[string]bool{".": true}}
	scratchParents := map[string]bool{}
	if pending != nil {
		for rel, rec := range pending.Desired.Entries {
			if rec.Hash != "" {
				scratchParents[filepath.Dir(rel)] = true
			}
		}
	}
	var walk func(directory, string) error
	walk = func(d directory, rel string) error {
		// Use a fresh directory stream for every scan (dup would share offset).
		stream, err := d.sub(".")
		if err != nil {
			return err
		}
		names, err := stream.Readdirnames(-1)
		stream.Close()
		if err != nil {
			return err
		}
		for _, name := range names {
			child := filepath.Join(rel, name)
			if !validPath(child) {
				return fmt.Errorf("unsupported path %q", child)
			}
			if err := d.enter(); err != nil {
				return err
			}
			info, err := os.Lstat(name)
			if err != nil {
				return fmt.Errorf("scan %q: %w", child, err)
			}
			if pending != nil && name == pending.Scratch && scratchParents[rel] {
				if !info.Mode().IsRegular() {
					return fmt.Errorf("invalid publish scratch path %q", child)
				}
				v.scratch = append(v.scratch, child)
				continue
			}
			switch {
			case info.IsDir():
				v.dirs[child] = true
				next, err := d.sub(name)
				if err != nil {
					return fmt.Errorf("scan %q: %w", child, err)
				}
				err = walk(next, child)
				next.Close()
				if err != nil {
					return err
				}
			case info.Mode().IsRegular():
				f, err := d.regular(name)
				if err != nil {
					return fmt.Errorf("read %q: %w", child, err)
				}
				hash, err := fileDigest(f)
				f.Close()
				if err != nil {
					return fmt.Errorf("hash %q: %w", child, err)
				}
				v.files[child] = hash
			default:
				return fmt.Errorf("symlink or special file at %q (mode %s)", child, info.Mode())
			}
		}
		return nil
	}
	err := walk(root, ".")
	return v, err
}

// openParent pins each ancestor; when creating parents, update the scanned
// view. EEXIST is not accepted for a supposedly absent component: it may be a
// case-folded alias of a different name, or an entry added after the scan.
func openParent(root directory, rel string, create *view) (directory, error) {
	d, err := root.sub(".")
	if err != nil {
		return directory{}, err
	}
	parent := filepath.Dir(rel)
	if parent == "." {
		return d, nil
	}
	prefix := "."
	for _, part := range strings.Split(parent, "/") {
		prefix = filepath.Join(prefix, part)
		if create != nil && !create.dirs[prefix] {
			if err = d.enter(); err == nil {
				err = os.Mkdir(part, 0o755)
			}
			if err == nil {
				err = d.Sync()
			}
			if err != nil {
				d.Close()
				return directory{}, fmt.Errorf("create parent %q: %w", prefix, err)
			}
			create.dirs[prefix] = true
		}
		next, err := d.sub(part)
		d.Close()
		if err != nil {
			return directory{}, fmt.Errorf("open parent %q: %w", prefix, err)
		}
		d = next
	}
	return d, nil
}

func requireLeaf(d directory, leaf string, exists bool) error {
	if err := d.enter(); err != nil {
		return err
	}
	info, err := os.Lstat(leaf)
	if errors.Is(err, fs.ErrNotExist) && !exists {
		return nil
	}
	if err != nil {
		return err
	}
	if !exists || !info.Mode().IsRegular() {
		return fmt.Errorf("unexpected entry %q (mode %s); refusing to overwrite", leaf, info.Mode())
	}
	return nil
}

func unlinkLeaf(d directory, leaf string) error {
	if err := d.enter(); err != nil {
		return err
	}
	if err := syscall.Unlink(leaf); err != nil {
		return err
	}
	return d.Sync()
}

// writeAtomic is for private metadata and CAS objects. Stage and rename within
// the same directory, persisting bytes before the rename and the name after it.
func writeAtomic(d directory, leaf string, write func(*os.File) error) error {
	if err := d.enter(); err != nil {
		return err
	}
	f, err := os.CreateTemp(".", ".stage-")
	if err != nil {
		return err
	}
	defer func() {
		if d.enter() == nil {
			_ = syscall.Unlink(f.Name())
		}
	}()
	err = write(f)
	if err == nil {
		err = f.Sync()
	}
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err == nil {
		err = d.enter()
	}
	if err == nil {
		err = os.Rename(f.Name(), leaf)
	}
	if err == nil {
		err = d.Sync()
	}
	return err
}
