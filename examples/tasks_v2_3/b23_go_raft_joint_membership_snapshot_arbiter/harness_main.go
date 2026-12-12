package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"os"
)

// This bridge hosts one physical node. The grader, not the bridge or the
// candidate, owns the network, client history, clock, and durable image.
type harnessRequest struct {
	Op     string  `json:"op"`
	Config *Config `json:"config"`
	Disk   []byte  `json:"disk"`
	Event  *Event  `json:"event"`
}

type harnessResponse struct {
	OK      bool     `json:"ok"`
	Effects *Effects `json:"effects,omitempty"`
}

func harnessRun(input io.Reader, output io.Writer) error {
	reader := bufio.NewReader(input)
	encoder := json.NewEncoder(output)
	var node Node
	var id string
	for {
		line, err := reader.ReadBytes('\n')
		if err == io.EOF && len(line) == 0 {
			return nil
		}
		if err != nil {
			return fmt.Errorf("read request: %w", err)
		}
		var req harnessRequest
		if err := json.Unmarshal(line, &req); err != nil {
			return fmt.Errorf("decode request: %w", err)
		}
		resp := harnessResponse{OK: true}
		switch req.Op {
		case "init":
			if node != nil || req.Config == nil || req.Config.ID == "" {
				return fmt.Errorf("init requires one physical node per process")
			}
			id = req.Config.ID
			node = NewNode(*req.Config, req.Disk)
			if node == nil {
				return fmt.Errorf("NewNode returned nil")
			}
		case "step":
			if node == nil || req.Event == nil {
				return fmt.Errorf("step requires initialized node and event")
			}
			effects := node.Step(*req.Event)
			for i := range effects.Packets {
				packet := &effects.Packets[i]
				if packet.From != "" && packet.From != id {
					return fmt.Errorf("node %q sent packet as %q", id, packet.From)
				}
				packet.From = id
			}
			resp.Effects = &effects
		default:
			return fmt.Errorf("unknown bridge operation %q", req.Op)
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
