package main

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"strings"
	"syscall"
)

const dirFlags = syscall.O_RDONLY | syscall.O_DIRECTORY

func validPath(name string) bool {
	return name != "." && fs.ValidPath(name) && !strings.ContainsRune(name, 0)
}

// Never resolve an untrusted component with a path-based open. In particular,
// checking a prefix and then opening an absolute path would race link swaps.
func child(dir *os.File, name string, flags int, mode uint32) (*os.File, error) {
	if name != "." && (!validPath(name) || strings.Contains(name, "/")) {
		return nil, fmt.Errorf("invalid filename %q", name)
	}
	fd, err := openAt(int(dir.Fd()), name, flags|syscall.O_CLOEXEC|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, mode)
	if err != nil {
		return nil, &os.PathError{Op: "openat", Path: name, Err: err}
	}
	return os.NewFile(uintptr(fd), name), nil
}

func parent(root *os.File, name string, create bool) (*os.File, string, error) {
	if !validPath(name) {
		return nil, "", fmt.Errorf("invalid relative path %q", name)
	}
	parts := strings.Split(name, "/")
	dir, err := child(root, ".", dirFlags, 0)
	if err != nil {
		return nil, "", err
	}
	for _, part := range parts[:len(parts)-1] {
		next, e := child(dir, part, dirFlags, 0)
		if create && errors.Is(e, fs.ErrNotExist) {
			e = mkdirAt(int(dir.Fd()), part, 0755)
			if e == nil || errors.Is(e, fs.ErrExist) {
				next, e = child(dir, part, dirFlags, 0)
			}
		}
		if create && e == nil {
			e = dir.Sync()
		}
		dir.Close()
		if e != nil {
			if next != nil {
				next.Close()
			}
			return nil, "", e
		}
		dir = next
	}
	return dir, parts[len(parts)-1], nil
}

func openRoot(arg string) (string, *os.File, error) {
	abs, err := filepath.Abs(arg)
	if err != nil {
		return "", nil, err
	}
	info, err := os.Lstat(abs)
	if err != nil {
		return "", nil, err
	}
	if !info.IsDir() {
		return "", nil, fmt.Errorf("not a real directory: %s", arg)
	}
	// Canonicalize user path aliases (e.g. /var on macOS), then pin the
	// canonical path component by component without following symlinks.
	abs, err = filepath.EvalSymlinks(abs)
	if err != nil {
		return "", nil, err
	}
	host, err := os.Open("/")
	if err != nil {
		return "", nil, err
	}
	defer host.Close()
	if abs == "/" {
		return "", nil, fmt.Errorf("the filesystem root cannot be used")
	}
	dir, name, err := parent(host, strings.TrimPrefix(abs, "/"), false)
	if err != nil {
		return "", nil, err
	}
	defer dir.Close()
	root, err := child(dir, name, dirFlags, 0)
	if err != nil {
		return "", nil, err
	}
	actual, err := root.Stat()
	if err != nil || !os.SameFile(info, actual) {
		root.Close()
		return "", nil, fmt.Errorf("directory changed while opening %s", arg)
	}
	return abs, root, nil
}

func regular(dir *os.File, name string, flags int, mode uint32) (*os.File, error) {
	file, err := child(dir, name, flags, mode)
	if err != nil {
		return nil, err
	}
	st, err := file.Stat()
	if err == nil && !st.Mode().IsRegular() {
		err = fmt.Errorf("not a regular file: %s", name)
	}
	if err != nil {
		file.Close()
		return nil, err
	}
	return file, nil
}

func unlink(dir *os.File, name string) error {
	err := unlinkAt(int(dir.Fd()), name)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("remove %q: %w", name, err)
	}
	return dir.Sync()
}

func digest(r io.Reader) (string, error) {
	h := sha256.New()
	if _, err := io.Copy(h, r); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func copyChecked(out io.Writer, in *os.File, hash string) error {
	got, err := digest(io.TeeReader(in, out))
	if err != nil {
		return err
	}
	if got != hash {
		return fmt.Errorf("content changed or staging damaged: %s", in.Name())
	}
	return nil
}

func writeAtomic(dir *os.File, leaf, scratch string, perm uint32, fill func(io.Writer) error) error {
	// A retry discards any uncommitted scratch bytes, not the live leaf.
	if err := unlink(dir, scratch); err != nil {
		return err
	}
	out, err := regular(dir, scratch, syscall.O_WRONLY|syscall.O_CREAT|syscall.O_EXCL, perm)
	if err != nil {
		return err
	}
	defer out.Close()
	if err := fill(out); err != nil {
		return err
	}
	if err := out.Sync(); err != nil {
		return err
	}
	if err := out.Close(); err != nil {
		return err
	}
	if err := renameAt(int(dir.Fd()), scratch, int(dir.Fd()), leaf); err != nil {
		return err
	}
	return dir.Sync()
}

type contents struct {
	files map[string]string
	dirs  map[string]bool
}

func scan(root *os.File) (contents, error) {
	view := contents{map[string]string{}, map[string]bool{}}
	dir, err := child(root, ".", dirFlags, 0)
	if err != nil {
		return view, err
	}
	defer dir.Close()
	return view, walk(dir, "", &view)
}

func walk(dir *os.File, prefix string, view *contents) error {
	entries, err := dir.ReadDir(-1)
	if err != nil {
		return err
	}
	for _, e := range entries {
		name := path.Join(prefix, e.Name())
		if e.Type()&(os.ModeType & ^os.ModeDir) != 0 {
			return fmt.Errorf("unsupported filesystem entry: %s", name)
		}
		f, err := child(dir, e.Name(), syscall.O_RDONLY, 0)
		if err != nil {
			return fmt.Errorf("scan %s: %w", name, err)
		}
		st, err := f.Stat()
		switch {
		case err != nil:
		case st.IsDir():
			view.dirs[name] = true
			err = walk(f, name, view)
		case st.Mode().IsRegular():
			view.files[name], err = digest(f)
		default:
			err = fmt.Errorf("unsupported filesystem entry: %s", name)
		}
		f.Close()
		if err != nil {
			return err
		}
	}
	return nil
}

func fileAt(root *os.File, name string) (*os.File, error) {
	dir, leaf, err := parent(root, name, false)
	if err != nil {
		return nil, err
	}
	defer dir.Close()
	return regular(dir, leaf, syscall.O_RDONLY, 0)
}

func persistFile(root *os.File, name string) error {
	// Sync the winning source as well, including the ancestry of directories
	// the user might just have created. Copying only syncs the destination.
	dir, leaf, err := parent(root, name, true)
	if err != nil {
		return err
	}
	defer dir.Close()
	f, err := regular(dir, leaf, syscall.O_RDONLY, 0)
	if err != nil {
		return err
	}
	defer f.Close()
	if err := f.Sync(); err != nil {
		return err
	}
	return dir.Sync()
}
