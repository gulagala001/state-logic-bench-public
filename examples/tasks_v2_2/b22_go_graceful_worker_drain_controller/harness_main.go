package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"reflect"
	"sync"
	"sync/atomic"
)

type harnessRequest struct {
	Op     string  `json:"op"`
	Config *Config `json:"config"`
	Event  *Event  `json:"event"`
	Events []Event `json:"events"`
}

type harnessReplyWire map[string]any

type harnessLease struct {
	id   string
	ctx  context.Context
	done <-chan struct{}
}

type harnessContextWire struct {
	Done bool `json:"done"`
	Err  bool `json:"err"`
}

type harnessSession struct {
	pool      Controller
	leases    map[string]harnessLease
	snapshots []*Snapshot
}

func harnessCaptureLease(lease *Lease) harnessLease {
	ctx := lease.Context
	if ctx == nil {
		panic("claim returned a nil lease context")
	}
	// An interface containing a typed nil is not equal to nil.
	v := reflect.ValueOf(ctx)
	switch v.Kind() {
	case reflect.Chan, reflect.Func, reflect.Map, reflect.Ptr, reflect.Slice:
		if v.IsNil() {
			panic("claim returned a nil lease context")
		}
	}
	done := ctx.Done()
	if done == nil {
		panic("claim returned a nil context Done channel")
	}
	return harnessLease{id: lease.ID, ctx: ctx, done: done}
}

func harnessProject(event Event, reply Reply) (harnessReplyWire, *harnessLease) {
	switch event.Op {
	case "submit":
		return harnessReplyWire{"accepted": reply.Accepted}, nil
	case "claim":
		if reply.Lease == nil {
			return harnessReplyWire{"lease": nil}, nil
		}
		lease := harnessCaptureLease(reply.Lease)
		return harnessReplyWire{"lease": lease.id}, &lease
	case "inspect":
		if reply.Snapshot == nil {
			panic("inspect returned a nil snapshot")
		}
		return harnessReplyWire{"snapshot": *reply.Snapshot}, nil
	default:
		return harnessReplyWire{}, nil
	}
}

func (h *harnessSession) rememberLease(lease *harnessLease) {
	if lease != nil {
		if _, exists := h.leases[lease.id]; !exists {
			h.leases[lease.id] = *lease
		}
	}
}

func (h *harnessSession) batch(events []Event) ([]harnessReplyWire, [][2]uint64) {
	replies := make([]harnessReplyWire, len(events))
	spans := make([][2]uint64, len(events))
	published := make([]*harnessLease, 2*len(events))
	start := make(chan struct{})
	var ready, finished sync.WaitGroup
	var stamp uint64
	ready.Add(len(events))
	finished.Add(len(events))
	for i, event := range events {
		go func(i int, event Event) {
			defer finished.Done()
			ready.Done()
			<-start
			began := atomic.AddUint64(&stamp, 1)
			reply := h.pool.Apply(event)
			ended := atomic.AddUint64(&stamp, 1)
			spans[i] = [2]uint64{began, ended}
			// Capture Done here, at lease publication. The only shared
			// bookkeeping uses disjoint array entries; Apply is not locked.
			replies[i], published[ended-1] = harnessProject(event, reply)
		}(i, event)
	}
	ready.Wait()
	close(start)
	finished.Wait()
	// Install captured leases in completion order rather than input order.
	for _, lease := range published {
		h.rememberLease(lease)
	}
	return replies, spans
}

func (h *harnessSession) contexts() map[string]harnessContextWire {
	result := make(map[string]harnessContextWire, len(h.leases))
	for id, lease := range h.leases {
		done := false
		select {
		case _, open := <-lease.done:
			if open {
				panic("context Done channel sent a value instead of closing")
			}
			done = true
		default:
		}
		result[id] = harnessContextWire{Done: done, Err: lease.ctx.Err() != nil}
	}
	return result
}

func (h *harnessSession) handle(req harnessRequest) (map[string]any, error) {
	resp := map[string]any{"ok": true}
	if req.Op != "init" && h.pool == nil {
		return nil, fmt.Errorf("pool has not been initialized")
	}
	switch req.Op {
	case "init":
		if req.Config == nil {
			return nil, fmt.Errorf("init requires config")
		}
		h.pool = NewPool(*req.Config)
		if h.pool == nil {
			return nil, fmt.Errorf("NewPool returned a nil controller")
		}
		h.leases = make(map[string]harnessLease)
		h.snapshots = nil
	case "step":
		if req.Event == nil {
			return nil, fmt.Errorf("step requires event")
		}
		event := *req.Event
		raw := h.pool.Apply(event)
		reply, lease := harnessProject(event, raw)
		h.rememberLease(lease)
		if event.Op == "inspect" {
			h.snapshots = append(h.snapshots, raw.Snapshot)
		}
		resp["reply"] = reply
	case "batch":
		if req.Events == nil {
			return nil, fmt.Errorf("batch requires events")
		}
		replies, spans := h.batch(req.Events)
		resp["replies"] = replies
		resp["spans"] = spans
	case "contexts":
		resp["contexts"] = h.contexts()
	case "snapshots":
		// Serialize the original inspection results again, not copies captured
		// by the encoder. An inspection must not alias mutable pool state.
		resp["snapshots"] = h.snapshots
	default:
		return nil, fmt.Errorf("unknown request op %q", req.Op)
	}
	return resp, nil
}

func harnessRun(input io.Reader, output io.Writer) error {
	reader := bufio.NewReader(input)
	encoder := json.NewEncoder(output)
	var session harnessSession
	for {
		line, err := reader.ReadBytes('\n')
		if err != nil && err != io.EOF {
			return fmt.Errorf("read request: %w", err)
		}
		if len(line) == 0 && err == io.EOF {
			return nil
		}
		var req harnessRequest
		if err := json.Unmarshal(line, &req); err != nil {
			return fmt.Errorf("decode request: %w", err)
		}
		resp, err := session.handle(req)
		if err != nil {
			return err
		}
		if err := encoder.Encode(resp); err != nil {
			return fmt.Errorf("write response: %w", err)
		}
	}
}

func main() {
	if err := harnessRun(os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "harness:", err)
		os.Exit(1)
	}
}
