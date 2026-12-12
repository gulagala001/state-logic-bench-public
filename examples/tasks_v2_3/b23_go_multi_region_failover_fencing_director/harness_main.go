package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
)

type harnessFrame struct {
	Config *Config `json:"config"`
	Events []Event `json:"events"`
}

func runHarness(in io.Reader, out io.Writer) error {
	dec, enc := json.NewDecoder(in), json.NewEncoder(out)
	var director Director
	for {
		var frame harnessFrame
		if err := dec.Decode(&frame); err != nil {
			if err == io.EOF {
				return nil
			}
			return err
		}
		if frame.Config != nil {
			director = NewDirector(*frame.Config)
		}
		if director == nil {
			return fmt.Errorf("expected an initialized director")
		}
		replies := make([]Reply, len(frame.Events))
		for i, event := range frame.Events {
			replies[i] = director.Step(event)
		}
		if err := enc.Encode(map[string]any{"replies": replies}); err != nil {
			return err
		}
	}
}

func main() {
	if err := runHarness(os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "harness:", err)
		os.Exit(1)
	}
}
