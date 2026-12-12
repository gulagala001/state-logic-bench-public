package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

const stateName = "mirror-state.json"
const objectsName = "mirror-objects"

type record struct {
	Hash       string `json:"sha256,omitempty"` // empty for a tombstone
	Generation uint64 `json:"generation"`
}

type manifest struct {
	Generation uint64            `json:"generation"`
	Entries    map[string]record `json:"entries"`
}

type conflict struct {
	Path string `json:"path"`
	Copy string `json:"copy,omitempty"`
}

// Desired is a complete materialized tree (plus history), not a side-specific
// mutation log. At any cut, diff the actual trees against this same manifest;
// the data to finish is independent of the current contents of either root.
type prepared struct {
	Desired   manifest   `json:"desired"`
	Scratch   string     `json:"scratch_leaf"`
	Conflicts []conflict `json:"conflicts"`
}

type state struct {
	Version   int         `json:"version"`
	Pair      [2]identity `json:"pair"`
	Committed manifest    `json:"committed"`
	Pending   *prepared   `json:"pending,omitempty"`
}

type envelope struct {
	Body json.RawMessage `json:"body"`
	Hash string          `json:"sha256"`
}

type store struct {
	meta    directory
	objects directory
}

func lockMeta(d directory) (*os.File, error) {
	if err := d.enter(); err != nil {
		return nil, err
	}
	fd, err := syscall.Open("mirror-lock", syscall.O_RDONLY|syscall.O_CREAT|syscall.O_NONBLOCK|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0o600)
	if err != nil {
		return nil, fmt.Errorf("open metadata lock: %w", err)
	}
	f := os.NewFile(uintptr(fd), "mirror-lock")
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		f.Close()
		return nil, fmt.Errorf("metadata lock is not a regular file: %v", err)
	}
	for {
		err = syscall.Flock(fd, syscall.LOCK_EX)
		if !errors.Is(err, syscall.EINTR) {
			break
		}
	}
	if err != nil {
		f.Close()
		return nil, fmt.Errorf("lock metadata: %w", err)
	}
	return f, nil
}

func (s *store) openObjects(create bool) error {
	if create {
		if err := s.meta.enter(); err != nil {
			return err
		}
		if err := os.Mkdir(objectsName, 0o700); err != nil && !errors.Is(err, fs.ErrExist) {
			return fmt.Errorf("create object store: %w", err)
		}
		if err := s.meta.Sync(); err != nil {
			return err
		}
	}
	d, err := s.meta.sub(objectsName)
	if err != nil {
		return fmt.Errorf("open object store: %w", err)
	}
	s.objects = d
	return nil
}

func isHex(value string, length int) bool {
	if len(value) != length {
		return false
	}
	for _, c := range value {
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f') {
			return false
		}
	}
	return true
}

func checkManifest(m manifest) error {
	if m.Entries == nil {
		return errors.New("missing manifest entries")
	}
	for path, r := range m.Entries {
		if !validPath(path) || r.Generation == 0 || r.Generation > m.Generation ||
			(r.Hash != "" && !isHex(r.Hash, 64)) {
			return fmt.Errorf("invalid manifest record for %q", path)
		}
		if r.Hash == "" {
			continue
		}
		for par := filepath.Dir(path); par != "."; par = filepath.Dir(par) {
			if m.Entries[par].Hash != "" {
				return fmt.Errorf("manifest has incompatible file and directory at %q", par)
			}
		}
	}
	return nil
}

func (s state) validate() error {
	if s.Version != 1 || s.Pair[0] == s.Pair[1] {
		return errors.New("invalid metadata version or binding")
	}
	if err := checkManifest(s.Committed); err != nil {
		return err
	}
	if s.Pending == nil {
		return nil
	}
	p := s.Pending
	if p.Desired.Generation <= s.Committed.Generation || p.Desired.Generation-s.Committed.Generation != 1 ||
		!strings.HasPrefix(p.Scratch, scratchPrefix) || !isHex(strings.TrimPrefix(p.Scratch, scratchPrefix), 32) || p.Conflicts == nil {
		return errors.New("invalid prepared transaction")
	}
	if err := checkManifest(p.Desired); err != nil {
		return err
	}
	for path, old := range s.Committed.Entries {
		r, ok := p.Desired.Entries[path]
		if !ok || r.Hash == old.Hash && r != old {
			return fmt.Errorf("invalid history for %q in prepared manifest", path)
		}
	}
	for path, r := range p.Desired.Entries {
		old := s.Committed.Entries[path]
		if (r.Hash != old.Hash || old.Generation == 0) && r.Generation != p.Desired.Generation {
			return fmt.Errorf("invalid generation for %q in prepared manifest", path)
		}
		if r.Hash != "" && filepath.Base(path) == p.Scratch {
			return fmt.Errorf("prepared scratch name conflicts with %q", path)
		}
	}
	seen := make(map[string]bool)
	for _, c := range p.Conflicts {
		if p.Desired.Entries[c.Path].Hash == "" || seen[c.Path] ||
			(c.Copy != "" && (c.Path == c.Copy || filepath.Dir(c.Path) != filepath.Dir(c.Copy) || p.Desired.Entries[c.Copy].Hash == "")) {
			return fmt.Errorf("invalid conflict entry for %q", c.Path)
		}
		seen[c.Path] = true
	}
	return nil
}

func decodeJSON(body []byte, dest any) error {
	d := json.NewDecoder(bytes.NewReader(body))
	d.DisallowUnknownFields()
	if err := d.Decode(dest); err != nil {
		return err
	}
	if err := d.Decode(new(any)); err != io.EOF {
		return errors.New("trailing data in metadata")
	}
	return nil
}

func (s store) load() (*state, error) {
	f, err := s.meta.regular(stateName)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	b, err := io.ReadAll(f)
	if err != nil {
		return nil, err
	}
	var e envelope
	if err := decodeJSON(b, &e); err != nil {
		return nil, fmt.Errorf("corrupt metadata envelope: %w", err)
	}
	if digestBytes(e.Body) != e.Hash {
		return nil, errors.New("corrupt metadata: manifest checksum mismatch")
	}
	var st state
	if err := decodeJSON(e.Body, &st); err != nil {
		return nil, fmt.Errorf("corrupt metadata body: %w", err)
	}
	if err := st.validate(); err != nil {
		return nil, fmt.Errorf("corrupt metadata: %w", err)
	}
	return &st, nil
}

func (s store) save(st *state, staged func()) error {
	if err := st.validate(); err != nil {
		return err
	}
	body, err := json.Marshal(st)
	if err != nil {
		return err
	}
	return writeAtomic(s.meta, stateName, func(f *os.File) error {
		if err := json.NewEncoder(f).Encode(envelope{body, digestBytes(body)}); err != nil {
			return err
		}
		if staged != nil {
			staged()
		}
		return nil
	})
}

type source struct {
	root directory
	rel  string
}

func (s source) open() (*os.File, error) {
	d, err := openParent(s.root, s.rel, nil)
	if err != nil {
		return nil, err
	}
	defer d.Close()
	return d.regular(filepath.Base(s.rel))
}

func checkObject(f *os.File, hash string) error {
	actual, err := fileDigest(f)
	if err != nil {
		return err
	}
	if actual != hash {
		return fmt.Errorf("corrupt object %s: SHA-256 mismatch", hash)
	}
	return nil
}

func (s store) checkObjects(m manifest) error {
	return s.ensureObjects(m, nil)
}

func (s store) ensureObjects(m manifest, sources map[string]source) error {
	seen := make(map[string]bool)
	for path, r := range m.Entries {
		hash := r.Hash
		if hash == "" || seen[hash] {
			continue
		}
		seen[hash] = true
		f, err := s.objects.regular(hash)
		if err == nil {
			err = checkObject(f, hash)
			f.Close()
		} else if src, ok := sources[hash]; ok && errors.Is(err, fs.ErrNotExist) {
			var data *os.File
			data, err = src.open()
			if err == nil {
				err = writeAtomic(s.objects, hash, func(temp *os.File) error {
					return copyChecked(temp, data, hash)
				})
				data.Close()
			}
		}
		if err != nil {
			return fmt.Errorf("object for %q: %w", path, err)
		}
	}
	// Some objects may have been renamed by a process interrupted before its
	// directory fsync, but inspected as already present on this retry.
	if sources != nil {
		return s.objects.Sync()
	}
	return nil
}

func copyChecked(dst io.Writer, src io.Reader, expected string) error {
	h := sha256.New()
	if _, err := io.Copy(io.MultiWriter(dst, h), src); err != nil {
		return err
	}
	if hex.EncodeToString(h.Sum(nil)) != expected {
		return fmt.Errorf("source changed or object is corrupt (expected SHA-256 %s)", expected)
	}
	return nil
}
