package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sync"
	"syscall"
	"time"
)

// Tail on demand. Persist one small snapshot per source, never all the log data.
type Relay struct {
	input, data string
	locks       sync.Map
}

type Position struct {
	Offsets map[uint64]int64
	Pending *Delivery
}

type Delivery struct {
	Record
	Inode uint64
	End   int64
}

func NewRelay(input, data string) *Relay {
	return &Relay{input: input, data: data}
}

func (r *Relay) lock(source string) func() {
	v, _ := r.locks.LoadOrStore(source, &sync.Mutex{})
	mu := v.(*sync.Mutex)
	mu.Lock()
	return mu.Unlock
}

func (r *Relay) load(source string) (Position, error) {
	pos := Position{Offsets: make(map[uint64]int64)}
	raw, err := os.ReadFile(filepath.Join(r.data, source+".json"))
	if os.IsNotExist(err) {
		return pos, nil
	}
	if err != nil {
		return pos, err
	}
	err = json.Unmarshal(raw, &pos)
	return pos, err
}

func (r *Relay) save(source string, pos Position) error {
	path := filepath.Join(r.data, source+".json")
	body, err := json.Marshal(pos)
	if err != nil {
		return err
	}
	if err = os.WriteFile(path+".tmp", body, 0600); err != nil {
		return err
	}
	return os.Rename(path+".tmp", path)
}

func firstComplete(file *os.File, source string, pos Position) (*Delivery, error) {
	info, err := file.Stat()
	if err != nil {
		return nil, err
	}
	inode := info.Sys().(*syscall.Stat_t).Ino
	start := pos.Offsets[inode]
	if _, err = file.Seek(start, io.SeekStart); err != nil {
		return nil, err
	}
	line, err := bufio.NewReader(file).ReadString('\n')
	if err == io.EOF {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	token := fmt.Sprintf("%s:%d:%d", source, inode, start)
	return &Delivery{Record{token, line[:len(line)-1]}, inode, start + int64(len(line))}, nil
}

func (r *Relay) peek(source string) (*Record, error) {
	defer r.lock(source)()
	pos, err := r.load(source)
	if err != nil {
		return nil, err
	}
	if pos.Pending != nil {
		return &pos.Pending.Record, nil
	}
	entries, err := os.ReadDir(r.input)
	if err != nil {
		return nil, err
	}
	pattern := regexp.MustCompile("^" + regexp.QuoteMeta(source) + `\.log(\.[0-9]+)?$`)
	for _, entry := range entries {
		if !entry.Type().IsRegular() || !pattern.MatchString(entry.Name()) {
			continue
		}
		f, err := os.Open(filepath.Join(r.input, entry.Name()))
		if os.IsNotExist(err) {
			continue
		}
		if err != nil {
			return nil, err
		}
		next, err := firstComplete(f, source, pos)
		f.Close()
		if err != nil {
			return nil, err
		}
		if next == nil {
			continue
		}
		pos.Pending = next
		if err = r.save(source, pos); err != nil {
			return nil, err
		}
		return &next.Record, nil
	}
	return nil, nil
}

func (r *Relay) Next(ctx context.Context, source string, wait time.Duration) (*Record, error) {
	end := time.Now().Add(wait)
	for {
		rec, err := r.peek(source)
		left := time.Until(end)
		if rec != nil || err != nil || left <= 0 {
			return rec, err
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(min(left, 25*time.Millisecond)):
		}
	}
}

func (r *Relay) Ack(source, token string) (bool, error) {
	defer r.lock(source)()
	pos, err := r.load(source)
	if err != nil || pos.Pending == nil || pos.Pending.Token != token {
		return false, err
	}
	pos.Offsets[pos.Pending.Inode] = pos.Pending.End
	pos.Pending = nil
	if err = r.save(source, pos); err != nil {
		return false, err
	}
	return true, nil
}
