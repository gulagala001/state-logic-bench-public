package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"syscall"
	"time"
)

const (
	journalName = "schedule.journal"
	frameMagic  = "FCJ1"
	headerSize  = len(frameMagic) + 8
	// Larger than a request formed from Unix argv even with JSON escaping.
	maxPayload = 64 << 20
)

// Each frame is magic | length | ^length | JSON request | SHA-256. A frame
// without its final digest is an uncommitted tail. We never replace or remove
// the journal inode: the lock on that inode covers replay, repair and append.
type journal struct {
	file *os.File
	dir  string
	end  int64
}

func openJournal(dir string) (*journal, error) {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	resolved, err := filepath.EvalSymlinks(dir)
	if err != nil {
		return nil, err
	}
	dir, err = filepath.Abs(resolved)
	if err != nil {
		return nil, err
	}
	f, err := os.OpenFile(filepath.Join(dir, journalName), os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, err
	}
	for {
		err = syscall.Flock(int(f.Fd()), syscall.LOCK_EX)
		if !errors.Is(err, syscall.EINTR) {
			break
		}
	}
	if err != nil {
		f.Close()
		return nil, fmt.Errorf("lock journal: %w", err)
	}
	return &journal{file: f, dir: dir}, nil
}

// Closing the descriptor releases its flock, including on process death.
func (j *journal) close() error {
	if j.file == nil {
		return nil
	}
	err := j.file.Close()
	j.file = nil
	return err
}

func (j *journal) replay() (*schedule, error) {
	info, err := j.file.Stat()
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New("journal must be a regular file")
	}
	s := emptySchedule()
	size := info.Size()
	r := bufio.NewReader(io.NewSectionReader(j.file, 0, size))
	for j.end < size {
		var hdr [headerSize]byte
		n, err := io.ReadFull(r, hdr[:])
		if err != nil && !errors.Is(err, io.ErrUnexpectedEOF) {
			return nil, err
		}
		prefix := min(n, len(frameMagic))
		if string(hdr[:prefix]) != frameMagic[:prefix] {
			return nil, fmt.Errorf("invalid frame magic at byte %d", j.end)
		}
		if n < headerSize {
			return s, j.truncateTail()
		}
		length := binary.BigEndian.Uint32(hdr[4:8])
		if length == 0 || length > maxPayload || binary.BigEndian.Uint32(hdr[8:12]) != ^length {
			return nil, fmt.Errorf("invalid frame length at byte %d", j.end)
		}
		frameSize := int64(headerSize) + int64(length) + sha256.Size
		if frameSize > size-j.end {
			return s, j.truncateTail()
		}
		frame := make([]byte, int(frameSize))
		copy(frame, hdr[:])
		if _, err := io.ReadFull(r, frame[headerSize:]); err != nil {
			return nil, err
		}
		endPayload := len(frame) - sha256.Size
		digest := sha256.Sum256(frame[:endPayload])
		if !bytes.Equal(digest[:], frame[endPayload:]) {
			return nil, fmt.Errorf("journal checksum mismatch at byte %d", j.end)
		}
		payload := frame[headerSize:endPayload]
		var c change
		if err := json.Unmarshal(payload, &c); err != nil {
			return nil, fmt.Errorf("decode journal frame at byte %d: %w", j.end, err)
		}
		encoded, err := json.Marshal(c)
		if err != nil || !bytes.Equal(encoded, payload) {
			return nil, fmt.Errorf("invalid journal request at byte %d", j.end)
		}
		if _, err := s.apply(c); err != nil {
			return nil, fmt.Errorf("invalid journal transition at byte %d: %w", j.end, err)
		}
		j.end += frameSize
	}
	return s, nil
}

func (j *journal) truncateTail() error {
	if err := j.file.Truncate(j.end); err != nil {
		return err
	}
	return j.file.Sync()
}

// On the first commit, make the journal's directory entry and any newly
// created ancestors durable before writing a publishable frame. Syncing the
// path also covers directories that a racing first writer just created.
func syncStatePath(dir string) error {
	for path := dir; ; path = filepath.Dir(path) {
		d, err := os.Open(path)
		if err != nil {
			return err
		}
		err = errors.Join(d.Sync(), d.Close())
		if err != nil {
			return err
		}
		if filepath.Dir(path) == path {
			return nil
		}
	}
}

func (j *journal) commit(c change, pause debugPause) error {
	payload, err := json.Marshal(c)
	if err != nil {
		return err
	}
	frameSize := int64(len(payload)) + int64(headerSize) + sha256.Size
	if len(payload) > maxPayload || frameSize > math.MaxInt64-j.end {
		return errors.New("journal frame cannot be appended")
	}
	prepared := make([]byte, headerSize+len(payload))
	copy(prepared, frameMagic)
	binary.BigEndian.PutUint32(prepared[4:8], uint32(len(payload)))
	binary.BigEndian.PutUint32(prepared[8:12], ^uint32(len(payload)))
	copy(prepared[headerSize:], payload)
	digest := sha256.Sum256(prepared)
	if j.end == 0 {
		if err := syncStatePath(j.dir); err != nil {
			return fmt.Errorf("sync state directories: %w", err)
		}
	}

	if _, err := j.file.WriteAt(prepared, j.end); err != nil {
		return errors.Join(err, j.truncateTail())
	}
	if err := j.file.Sync(); err != nil {
		return errors.Join(err, j.truncateTail())
	}
	if err := pause.wait(); err != nil {
		return errors.Join(err, j.truncateTail())
	}
	// The digest publishes the prepared request. No acknowledgement precedes
	// the sync, and observers cannot read the frame until the lock is released.
	if _, err := j.file.WriteAt(digest[:], j.end+int64(len(prepared))); err != nil {
		return errors.Join(err, j.truncateTail())
	}
	if err := j.file.Sync(); err != nil {
		return errors.Join(err, j.truncateTail())
	}
	j.end += frameSize
	return nil
}

type debugPause struct {
	enabled bool
	ms      int64
}

func (p debugPause) wait() error {
	if !p.enabled {
		return nil
	}
	if _, err := fmt.Fprintln(os.Stderr, "debug-pause"); err != nil {
		return err
	}
	// Split very large millisecond values to keep the Duration conversion safe.
	const maxChunk = math.MaxInt64 / int64(time.Millisecond)
	for p.ms > 0 {
		chunk := min(p.ms, maxChunk)
		time.Sleep(time.Duration(chunk) * time.Millisecond)
		p.ms -= chunk
	}
	return nil
}
