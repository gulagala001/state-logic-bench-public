package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

const scratchPrefix = ".job-tmp-"

// The controller exclusively owns this directory. Each job and its lease,
// epoch and cancellation intent are one atomic persistence unit. Only the
// renamed records are authoritative; a worker never reads disk state itself.
type store struct {
	dir  *os.File
	lock *os.File
}

func syncDir(path string) error {
	dir, err := os.Open(path)
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

func ensureDir(path string) error {
	info, err := os.Stat(path)
	if err == nil {
		if !info.IsDir() {
			return fmt.Errorf("not a directory: %s", path)
		}
		return nil
	}
	if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	parent := filepath.Dir(path)
	if err := ensureDir(parent); err != nil {
		return err
	}
	if err := os.Mkdir(path, 0700); err != nil && !errors.Is(err, os.ErrExist) {
		return err
	}
	return syncDir(parent)
}

func openStore(path string) (*store, map[string]savedJob, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return nil, nil, err
	}
	if err := ensureDir(abs); err != nil {
		return nil, nil, err
	}
	lock, err := os.OpenFile(filepath.Join(abs, ".controller.lock"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, nil, err
	}
	for {
		err = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
		if !errors.Is(err, syscall.EINTR) {
			break
		}
	}
	if err != nil {
		lock.Close()
		return nil, nil, fmt.Errorf("lock state directory: %w", err)
	}
	dir, err := os.Open(abs)
	if err != nil {
		lock.Close()
		return nil, nil, err
	}
	s := &store{dir: dir, lock: lock}
	jobs, err := s.load()
	if err != nil {
		s.close()
		return nil, nil, err
	}
	return s, jobs, nil
}

func (s *store) close() {
	s.dir.Close()
	// Do not unlink the lock inode; closing releases the kernel lock.
	s.lock.Close()
}

func jobFilename(id string) string { return "job-" + digest(id) + ".json" }

func (s *store) load() (map[string]savedJob, error) {
	entries, err := os.ReadDir(s.dir.Name())
	if err != nil {
		return nil, err
	}
	jobs := make(map[string]savedJob)
	for _, e := range entries {
		name := e.Name()
		path := filepath.Join(s.dir.Name(), name)
		if strings.HasPrefix(name, scratchPrefix) && e.Type().IsRegular() {
			if err := os.Remove(path); err != nil {
				return nil, err
			}
			continue
		}
		if !strings.HasPrefix(name, "job-") || !strings.HasSuffix(name, ".json") {
			continue
		}
		if !e.Type().IsRegular() {
			return nil, fmt.Errorf("not a regular state file: %s", name)
		}
		var j savedJob
		data, err := os.ReadFile(path)
		if err != nil {
			return nil, err
		}
		if err := json.Unmarshal(data, &j); err != nil {
			return nil, fmt.Errorf("read state file %s: %w", name, err)
		}
		if name != jobFilename(j.ID) || !j.valid() {
			return nil, fmt.Errorf("invalid state file: %s", name)
		}
		jobs[j.ID] = j
	}
	if err := s.dir.Sync(); err != nil {
		return nil, err
	}
	return jobs, nil
}

func (j savedJob) valid() bool {
	if j.Submission.validate() != nil || j.EnqueuedAt <= 0 || j.Epoch < 0 {
		return false
	}
	if j.Status == succeeded {
		return j.Epoch > 0 && !j.CancelPending && j.LeaseUntil == 0 && label(j.Worker) &&
			j.Receipt != "" && j.Result == digest(j.Payload)
	}
	if j.Result != "" || j.Receipt != "" {
		return false
	}
	switch j.Status {
	case queued:
		return j.Epoch == 0 && !j.CancelPending && j.Worker == "" && j.LeaseUntil == 0
	case canceled:
		return !j.CancelPending && j.Worker == "" && j.LeaseUntil == 0
	case running:
		return j.Epoch > 0 && label(j.Worker) &&
			((j.CancelPending && j.LeaseUntil == 0) || (!j.CancelPending && j.LeaseUntil > 0))
	default:
		return false
	}
}

func (s *store) save(j savedJob) error {
	f, err := os.CreateTemp(s.dir.Name(), scratchPrefix+"*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	defer f.Close()
	if err := json.NewEncoder(f).Encode(j); err != nil {
		return err
	}
	if err := f.Sync(); err != nil {
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	if err := os.Rename(f.Name(), filepath.Join(s.dir.Name(), jobFilename(j.ID))); err != nil {
		return err
	}
	return s.dir.Sync()
}
