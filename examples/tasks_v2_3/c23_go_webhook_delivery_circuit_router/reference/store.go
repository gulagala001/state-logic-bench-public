package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"time"
)

// The lock inode is permanent. Locking state.json itself would lock the wrong
// inode after rename. Each transaction opens its own descriptor, so this also
// serializes goroutines in the same process. Callbacks perform no network I/O.
type store struct{ dir string }

func openStore(dir string) (*store, error) {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	s := &store{dir: dir}
	if err := s.view(context.Background(), func(*state) error { return nil }); err != nil {
		return nil, err
	}
	return s, nil
}

func (s *store) view(ctx context.Context, read func(*state) error) error {
	return s.transact(ctx, false, func(st *state) (bool, error) { return false, read(st) })
}

func (s *store) update(ctx context.Context, change func(*state) (bool, error)) error {
	return s.transact(ctx, true, change)
}

func (s *store) transact(ctx context.Context, write bool, callback func(*state) (bool, error)) error {
	lock, err := os.OpenFile(filepath.Join(s.dir, "state.lock"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return err
	}
	defer lock.Close() // releases the flock, including on process death

	mode := syscall.LOCK_SH
	if write {
		mode = syscall.LOCK_EX
	}
	wait, stop := context.WithTimeout(ctx, time.Second)
	defer stop()
	for {
		if err := wait.Err(); err != nil {
			return fmt.Errorf("state lock: %w", err)
		}
		err = syscall.Flock(int(lock.Fd()), mode|syscall.LOCK_NB)
		if err == nil {
			break
		}
		if !errors.Is(err, syscall.EWOULDBLOCK) && !errors.Is(err, syscall.EINTR) {
			return err
		}
		timer := time.NewTimer(5 * time.Millisecond)
		select {
		case <-wait.Done():
			timer.Stop()
			return fmt.Errorf("state lock: %w", wait.Err())
		case <-timer.C:
		}
	}

	file := filepath.Join(s.dir, "state.json")
	data, err := os.ReadFile(file)
	st := state{Version: schemaVersion, Endpoints: make(map[string]map[string]*endpointState)}
	switch {
	case err == nil:
		st = state{}
		if err := json.Unmarshal(data, &st); err != nil {
			return fmt.Errorf("decode state: %w", err)
		}
		if st.Version != schemaVersion || st.Endpoints == nil {
			return fmt.Errorf("invalid or unsupported state format (version %d)", st.Version)
		}
	case !errors.Is(err, os.ErrNotExist):
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	dirty, err := callback(&st)
	if err != nil || !dirty {
		return err
	}
	return s.save(file, &st)
}

// Stage on the same filesystem, flush bytes, replace atomically, then flush
// the directory entry before acknowledging. A killed writer leaves either the
// previous snapshot or the complete replacement, never a truncated snapshot.
func (s *store) save(file string, st *state) error {
	dir, err := os.Open(s.dir)
	if err != nil {
		return err
	}
	defer dir.Close()
	staging := filepath.Join(s.dir, "state.next")
	if err := os.Remove(staging); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	out, err := os.OpenFile(staging, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	defer os.Remove(staging)
	if err = json.NewEncoder(out).Encode(st); err == nil {
		err = out.Sync()
	}
	if closeErr := out.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	if err := os.Rename(staging, file); err != nil {
		return err
	}
	return dir.Sync()
}
