package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"os"
)

// This private NDJSON bridge only drives the public coordinator port. The
// verifier owns the clock, partner behavior, and interpretation of effects.
// Each init replaces the coordinator; event calls are serialized in input order.
type harnessRequest struct {
	Op    string `json:"op"`
	Event *Event `json:"event"`
}

type harnessResponse struct {
	Effects []Effect `json:"effects"`
}

func harnessRun(input io.Reader, output io.Writer) (err error) {
	// Do not mistake a panicking candidate for a successful empty reply or
	// continue using it after a panic. Do not format arbitrary panic values.
	defer func() {
		if recover() != nil {
			err = fmt.Errorf("bridge panicked during request processing")
		}
	}()

	reader := bufio.NewReader(input)
	encoder := json.NewEncoder(output)
	var coordinator Coordinator
	for {
		line, readErr := reader.ReadBytes('\n')
		if readErr != nil && readErr != io.EOF {
			return fmt.Errorf("read request: %w", readErr)
		}
		if len(line) == 0 && readErr == io.EOF {
			return nil
		}
		var req harnessRequest
		if err := json.Unmarshal(line, &req); err != nil {
			return fmt.Errorf("decode request: %w", err)
		}

		var effects []Effect
		switch req.Op {
		case "init":
			coordinator = NewCoordinator()
			if coordinator == nil {
				return fmt.Errorf("NewCoordinator returned nil")
			}
		case "event":
			if coordinator == nil || req.Event == nil {
				return fmt.Errorf("event requires an initialized coordinator and an event")
			}
			effects = coordinator.Handle(*req.Event)
		default:
			return fmt.Errorf("unknown bridge operation")
		}

		if effects == nil {
			effects = []Effect{}
		}
		if err := encoder.Encode(harnessResponse{Effects: effects}); err != nil {
			return fmt.Errorf("write response: %w", err)
		}
	}
}

func main() {
	// Match ProcessSession's process-failure path: protocol or runtime errors
	// exit nonzero with diagnostics on stderr, not a normal response on stdout.
	if err := harnessRun(os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "harness:", err)
		os.Exit(1)
	}
}
