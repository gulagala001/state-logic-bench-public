package main

import (
	"context"
	"os"
	"path/filepath"
	"regexp"
	"sync"
	"time"
)

type Relay struct {
	input, data string
	feeds       sync.Map
}

type feed struct {
	mu            sync.Mutex
	spool         *spool
	fault         error
	ready         chan struct{}
	input, source string
	pattern       *regexp.Regexp
}

func NewRelay(input, data string) *Relay { return &Relay{input: input, data: data} }

func (r *Relay) stream(source string) *feed {
	init := sync.OnceValue(func() *feed {
		queue, err := openSpool(filepath.Join(r.data, source+".jsonl"))
		f := &feed{
			spool: queue, fault: err, ready: make(chan struct{}),
			input: r.input, source: source,
			pattern: regexp.MustCompile("^" + regexp.QuoteMeta(source) + `\.log(\.[0-9]+)?$`),
		}
		if err == nil {
			go f.follow()
		}
		return f
	})
	v, _ := r.feeds.LoadOrStore(source, init)
	return v.(func() *feed)()
}

// Caller holds mu so the watcher and a snapshot share a single durable cursor.
func (f *feed) scan() {
	if f.fault != nil {
		return
	}
	files, err := os.ReadDir(f.input)
	if err == nil {
		for _, entry := range files {
			if entry.Type().IsRegular() && f.pattern.MatchString(entry.Name()) {
				if err = f.spool.harvest(f.source, filepath.Join(f.input, entry.Name())); err != nil {
					break
				}
			}
		}
	}
	f.fault = err
	if err != nil || len(f.spool.queue) > 0 {
		close(f.ready)
		f.ready = make(chan struct{})
	}
}

func (f *feed) follow() {
	ticker := time.NewTicker(40 * time.Millisecond)
	defer ticker.Stop()
	for {
		f.mu.Lock()
		f.scan()
		err := f.fault
		f.mu.Unlock()
		if err != nil {
			return
		}
		<-ticker.C
	}
}

func (r *Relay) Next(ctx context.Context, source string, wait time.Duration) (*Record, error) {
	f := r.stream(source)
	timer := time.NewTimer(wait)
	defer timer.Stop()
	for {
		f.mu.Lock()
		if wait == 0 && f.fault == nil && len(f.spool.queue) == 0 {
			// A zero wait samples the files now, not at the last ticker event.
			f.scan()
		}
		if f.fault != nil {
			err := f.fault
			f.mu.Unlock()
			return nil, err
		}
		if len(f.spool.queue) > 0 {
			if !f.spool.shown {
				f.fault = f.spool.record(change{Kind: "present"})
			}
			row, err := f.spool.queue[0], f.fault
			f.mu.Unlock()
			return row, err
		}
		ready := f.ready
		f.mu.Unlock()
		select {
		case <-ready:
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-timer.C:
			return nil, nil
		}
	}
}

func (r *Relay) Ack(source, token string) (bool, error) {
	f := r.stream(source)
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.fault != nil || !f.spool.shown || token != f.spool.queue[0].Token {
		return false, f.fault
	}
	f.fault = f.spool.record(change{Kind: "remove"})
	return f.fault == nil, f.fault
}
