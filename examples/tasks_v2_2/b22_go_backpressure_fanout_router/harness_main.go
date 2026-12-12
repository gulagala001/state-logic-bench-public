package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"sync"
	"sync/atomic"
)

type harnessRequest struct {
	Op       string    `json:"op"`
	Config   *Config   `json:"config"`
	Command  *Command  `json:"command"`
	Commands []Command `json:"commands"`
}

type harnessSession struct {
	router Router
	saved  []Result
}

func (h *harnessSession) batch(commands []Command) ([]Result, [][2]uint64) {
	results := make([]Result, len(commands))
	spans := make([][2]uint64, len(commands))
	start := make(chan struct{})
	var ready, finished sync.WaitGroup
	var clock atomic.Uint64
	ready.Add(len(commands))
	finished.Add(len(commands))
	for i, command := range commands {
		go func(i int, command Command) {
			defer finished.Done()
			ready.Done()
			<-start
			begin := clock.Add(1)
			results[i] = h.router.Apply(command)
			spans[i] = [2]uint64{begin, clock.Add(1)}
		}(i, command)
	}
	ready.Wait()
	close(start)
	finished.Wait()
	return results, spans
}

func (h *harnessSession) handle(req harnessRequest) (map[string]any, error) {
	response := map[string]any{"ok": true}
	if req.Op != "init" && h.router == nil {
		return nil, fmt.Errorf("router has not been initialized")
	}
	switch req.Op {
	case "init":
		if req.Config == nil {
			return nil, fmt.Errorf("init requires config")
		}
		h.router = NewRouter(*req.Config)
		if h.router == nil {
			return nil, fmt.Errorf("NewRouter returned a nil router")
		}
		h.saved = make([]Result, 0)
	case "step":
		if req.Command == nil {
			return nil, fmt.Errorf("step requires command")
		}
		result := h.router.Apply(*req.Command)
		h.saved = append(h.saved, result)
		response["result"] = result
	case "batch":
		if req.Commands == nil {
			return nil, fmt.Errorf("batch requires commands")
		}
		response["results"], response["spans"] = h.batch(req.Commands)
	case "saved":
		// Re-encode the original values (including their pointers), not their
		// earlier wire representation, to detect changes to returned snapshots.
		response["results"] = h.saved
	default:
		return nil, fmt.Errorf("unknown request op %q", req.Op)
	}
	return response, nil
}

func harnessRun(input io.Reader, output io.Writer) error {
	decoder := json.NewDecoder(input)
	encoder := json.NewEncoder(output)
	var session harnessSession
	for {
		var req harnessRequest
		if err := decoder.Decode(&req); err != nil {
			if err == io.EOF {
				return nil
			}
			return fmt.Errorf("decode request: %w", err)
		}
		response, err := session.handle(req)
		if err != nil {
			return err
		}
		if err := encoder.Encode(response); err != nil {
			return fmt.Errorf("encode response: %w", err)
		}
	}
}

func main() {
	if err := harnessRun(os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "harness:", err)
		os.Exit(1)
	}
}
