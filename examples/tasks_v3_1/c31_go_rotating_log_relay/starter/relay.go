package main

import (
	"bufio"
	"context"
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"time"
)

// Prototype: replay a small active log to a single local consumer.
type Relay struct {
	input     string
	mu        sync.Mutex
	positions map[string]int
}

func NewRelay(input, data string) *Relay {
	return &Relay{input: input, positions: make(map[string]int)}
}

func (r *Relay) Next(ctx context.Context, source string, wait time.Duration) (*Record, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	file, err := os.Open(filepath.Join(r.input, source+".log"))
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	defer file.Close()
	scan := bufio.NewScanner(file)
	for i := 0; scan.Scan(); i++ {
		if i == r.positions[source] {
			return &Record{fmt.Sprintf("%s:%d", source, i), scan.Text()}, nil
		}
	}
	return nil, scan.Err()
}

func (r *Relay) Ack(source, token string) (bool, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if token != fmt.Sprintf("%s:%d", source, r.positions[source]) {
		return false, nil
	}
	r.positions[source]++
	return true, nil
}
