package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"sync"
	"sync/atomic"
)

type harnessRequest struct {
	Op     string  `json:"op"`
	Config *Config `json:"config"`
	Event  *Event  `json:"event"`
	Events []Event `json:"events"`
}

type harnessSession struct {
	arbiter   Arbiter
	snapshots []*Snapshot
	leases    []*Lease
}

func harnessProject(event Event, reply Reply) map[string]any {
	switch event.Op {
	case "inspect":
		return map[string]any{"snapshot": reply.Snapshot}
	case "claim":
		return map[string]any{"accepted": reply.Accepted, "lease": reply.Lease}
	default:
		return map[string]any{"accepted": reply.Accepted}
	}
}

func (h *harnessSession) retain(event Event, reply Reply) {
	if event.Op == "inspect" {
		h.snapshots = append(h.snapshots, reply.Snapshot)
	}
	if event.Op == "claim" && reply.Lease != nil {
		h.leases = append(h.leases, reply.Lease)
	}
}

func (h *harnessSession) batch(events []Event) ([]map[string]any, [][2]uint64) {
	raw := make([]Reply, len(events))
	spans := make([][2]uint64, len(events))
	start := make(chan struct{})
	var ready, done sync.WaitGroup
	var stamp atomic.Uint64
	ready.Add(len(events))
	done.Add(len(events))
	for i, event := range events {
		go func(i int, event Event) {
			defer done.Done()
			ready.Done()
			<-start
			began := stamp.Add(1)
			raw[i] = h.arbiter.Apply(event)
			spans[i] = [2]uint64{began, stamp.Add(1)}
		}(i, event)
	}
	ready.Wait()
	close(start)
	done.Wait()

	replies := make([]map[string]any, len(events))
	for i, event := range events {
		replies[i] = harnessProject(event, raw[i])
		h.retain(event, raw[i])
	}
	return replies, spans
}

func (h *harnessSession) handle(req harnessRequest) (map[string]any, error) {
	result := map[string]any{"ok": true}
	if req.Op != "init" && h.arbiter == nil {
		return nil, fmt.Errorf("arbiter has not been initialized")
	}
	switch req.Op {
	case "init":
		if req.Config == nil {
			return nil, fmt.Errorf("init requires config")
		}
		h.arbiter = NewArbiter(*req.Config)
		if h.arbiter == nil {
			return nil, fmt.Errorf("NewArbiter returned a nil arbiter")
		}
		h.snapshots, h.leases = make([]*Snapshot, 0), make([]*Lease, 0)
	case "step":
		if req.Event == nil {
			return nil, fmt.Errorf("step requires event")
		}
		event := *req.Event
		reply := h.arbiter.Apply(event)
		h.retain(event, reply)
		result["reply"] = harnessProject(event, reply)
	case "batch":
		if len(req.Events) == 0 {
			return nil, fmt.Errorf("batch requires events")
		}
		result["replies"], result["spans"] = h.batch(req.Events)
	case "retained":
		// Read the original objects again, not a copy made by the harness.
		result["snapshots"], result["leases"] = h.snapshots, h.leases
	default:
		return nil, fmt.Errorf("unknown request %q", req.Op)
	}
	return result, nil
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
