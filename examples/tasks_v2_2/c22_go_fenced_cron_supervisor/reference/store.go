package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"
)

const (
	lockName      = ".lock"
	snapshotName  = "schedule.json"
	scratchPrefix = ".schedule-tmp-"
)

// Only schedule.json is authoritative. The checksum detects unintended edits
// and corruption even when the resulting JSON still passes structural checks.
type snapshot struct {
	State  json.RawMessage `json:"state"`
	SHA256 string          `json:"sha256"`
}

func decodeJSON(raw []byte, into any) error {
	d := json.NewDecoder(bytes.NewReader(raw))
	d.DisallowUnknownFields()
	if err := d.Decode(into); err != nil {
		return err
	}
	if _, err := d.Token(); err != io.EOF {
		return errors.New("trailing data after JSON value")
	}
	return nil
}

func load(path string) (db *database, fresh bool, err error) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if errors.Is(err, os.ErrNotExist) {
		return newDatabase(), true, nil
	}
	if err != nil {
		return nil, false, err
	}
	defer f.Close()
	if info, err := f.Stat(); err != nil {
		return nil, false, err
	} else if !info.Mode().IsRegular() {
		return nil, false, fmt.Errorf("%s is not a regular file", path)
	}
	raw, err := io.ReadAll(f)
	if err != nil {
		return nil, false, err
	}
	if !utf8.Valid(raw) {
		return nil, false, errors.New("snapshot contains invalid UTF-8")
	}
	var snap snapshot
	if err := decodeJSON(raw, &snap); err != nil {
		return nil, false, fmt.Errorf("decode snapshot: %w", err)
	}
	sum := sha256.Sum256(snap.State)
	if hex.EncodeToString(sum[:]) != snap.SHA256 {
		return nil, false, errors.New("snapshot checksum mismatch")
	}
	if err := decodeJSON(snap.State, &db); err != nil {
		return nil, false, fmt.Errorf("decode schedule: %w", err)
	}
	if db == nil {
		return nil, false, errors.New("snapshot is missing its schedule")
	}
	if err := db.validate(); err != nil {
		return nil, false, fmt.Errorf("invalid schedule: %w", err)
	}
	return db, false, nil
}

func syncDirectory(path string) error {
	dir, err := os.Open(path)
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

// Make each missing component in order. Sync the parent's entry in its own
// parent before creating beneath it: the parent may have become visible in a
// concurrent invocation that has not yet issued its sync. The final directory
// entry is separately synced before publishing the first snapshot.
func ensureDirectory(path string) error {
	info, err := os.Stat(path)
	if err == nil {
		if !info.IsDir() {
			return fmt.Errorf("%s is not a directory", path)
		}
		return nil
	}
	parent := filepath.Dir(path)
	if !errors.Is(err, os.ErrNotExist) || parent == path {
		return err
	}
	if err := ensureDirectory(parent); err != nil {
		return err
	}
	if err := syncDirectory(filepath.Dir(parent)); err != nil {
		return fmt.Errorf("sync ancestor of %s: %w", path, err)
	}
	if err := os.Mkdir(path, 0700); err != nil {
		if !errors.Is(err, os.ErrExist) {
			return err
		}
		info, err := os.Stat(path)
		if err != nil {
			return err
		}
		if !info.IsDir() {
			return fmt.Errorf("%s is not a directory", path)
		}
	}
	return nil
}

func openLock(dir string) (*os.File, error) {
	// Never unlink or replace this inode; a blocked waiter may already have
	// an open file descriptor for it. Closing its fd (including at process
	// death) releases the kernel lock.
	lock, err := os.OpenFile(filepath.Join(dir, lockName), os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
	if err != nil {
		return nil, err
	}
	info, err := lock.Stat()
	if err == nil && !info.Mode().IsRegular() {
		err = errors.New("lock is not a regular file")
	}
	if err == nil {
		for {
			err = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX)
			if !errors.Is(err, syscall.EINTR) {
				break
			}
		}
	}
	if err != nil {
		lock.Close()
		return nil, err
	}
	return lock, nil
}

// All commands take the same lock before cleaning scratch. A scratch file can
// therefore only belong to an attempt that already released the lock or died.
func cleanupScratch(dir string) error {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	removed := false
	for _, entry := range entries {
		if !strings.HasPrefix(entry.Name(), scratchPrefix) || !entry.Type().IsRegular() {
			continue
		}
		if err := os.Remove(filepath.Join(dir, entry.Name())); err != nil {
			return err
		}
		removed = true
	}
	if removed {
		return syncDirectory(dir)
	}
	return nil
}

func debugPause(ms int64) error {
	if _, err := fmt.Fprintln(os.Stderr, "debug-pause"); err != nil {
		return err
	}
	const maxSleepMS = int64(math.MaxInt64 / time.Millisecond)
	for ms > maxSleepMS {
		time.Sleep(time.Duration(maxSleepMS) * time.Millisecond)
		ms -= maxSleepMS
	}
	time.Sleep(time.Duration(ms) * time.Millisecond)
	return nil
}

func save(dir, path string, db *database, o options) error {
	state, err := json.Marshal(db)
	if err != nil {
		return err
	}
	sum := sha256.Sum256(state)
	f, err := os.CreateTemp(dir, scratchPrefix+"*")
	if err != nil {
		return err
	}
	scratch := f.Name()
	defer os.Remove(scratch)
	defer f.Close()
	if err := json.NewEncoder(f).Encode(snapshot{State: state, SHA256: hex.EncodeToString(sum[:])}); err != nil {
		return err
	}
	if err := f.Sync(); err != nil {
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	if o.pauseSet {
		if err := debugPause(o.pause); err != nil {
			return err
		}
	}
	if err := os.Rename(scratch, path); err != nil {
		return err
	}
	if err := syncDirectory(dir); err != nil {
		// Once rename succeeds, a filesystem sync failure makes the commit
		// outcome uncertain. Do not acknowledge it or attempt a second rename.
		return fmt.Errorf("snapshot published but durability could not be confirmed: %w", err)
	}
	return nil
}

func serve(o options) (any, error) {
	dir, err := filepath.Abs(o.state)
	if err != nil {
		return nil, err
	}
	if err := ensureDirectory(dir); err != nil {
		return nil, fmt.Errorf("prepare state directory: %w", err)
	}
	lock, err := openLock(dir)
	if err != nil {
		return nil, fmt.Errorf("lock state: %w", err)
	}
	defer lock.Close()
	if err := cleanupScratch(dir); err != nil {
		return nil, fmt.Errorf("clean abandoned snapshot: %w", err)
	}
	path := filepath.Join(dir, snapshotName)
	db, fresh, err := load(path)
	if err != nil {
		return nil, fmt.Errorf("read state: %w", err)
	}
	switch o.command {
	case "verify":
		return success(), nil
	case "inspect":
		j := db.Jobs[o.job]
		if j == nil {
			return nil, fmt.Errorf("unknown job %q", o.job)
		}
		return inspection{id: o.job, j: j}, nil
	}
	if o.now < db.Clock {
		return nil, fmt.Errorf("--now-ms %d is older than the committed clock %d", o.now, db.Clock)
	}
	result, err := db.change(o)
	if err != nil {
		return nil, err
	}
	db.Clock = o.now
	if fresh {
		if err := syncDirectory(filepath.Dir(dir)); err != nil {
			return nil, fmt.Errorf("sync new state directory entry: %w", err)
		}
	}
	if err := save(dir, path, db, o); err != nil {
		return nil, fmt.Errorf("commit state: %w", err)
	}
	return result, nil
}
