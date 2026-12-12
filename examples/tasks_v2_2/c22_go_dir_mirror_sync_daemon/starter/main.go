package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"time"
)

type baseline struct {
	Left       string            `json:"left"`
	Right      string            `json:"right"`
	Generation uint64            `json:"generation"`
	Files      map[string]string `json:"files"`
}

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "mirror-sync:", err)
		os.Exit(1)
	}
}

func run(args []string) error {
	flags := flag.NewFlagSet("mirror-sync", flag.ContinueOnError)
	left := flags.String("left", "", "left working directory")
	right := flags.String("right", "", "right working directory")
	meta := flags.String("meta", "", "mirror state directory")
	pause := flags.Int("debug-pause-ms", 0, "sync with file changes only: emit 'mirror-sync: write paused' to stderr in the write window before publishing, then 'mirror-sync: publish paused' after the first visible creation, update, or deletion; pause this many milliseconds at each marker")
	flags.Usage = func() {
		fmt.Fprintln(flags.Output(), "usage: mirror-sync --left DIR --right DIR --meta DIR [--debug-pause-ms N] init|sync|status|verify")
		flags.PrintDefaults()
	}
	if err := flags.Parse(args); errors.Is(err, flag.ErrHelp) {
		return nil
	} else if err != nil {
		return err
	}
	if flags.NArg() != 1 || *left == "" || *right == "" || *meta == "" || *pause < 0 {
		flags.Usage()
		return fmt.Errorf("expected three directories, a nonnegative pause, and one command")
	}
	command := flags.Arg(0)
	switch command {
	case "init", "sync", "status", "verify":
	default:
		return fmt.Errorf("unknown command %q", command)
	}
	roots, err := realDirectories(*left, *right, *meta)
	if err != nil {
		return err
	}
	l, err := scan(roots[0])
	if err != nil {
		return err
	}
	r, err := scan(roots[1])
	if err != nil {
		return err
	}
	statePath := filepath.Join(roots[2], "baseline.json")
	state, err := loadBaseline(statePath)
	if command == "init" && errors.Is(err, os.ErrNotExist) {
		return saveBaseline(statePath, baseline{Left: roots[0], Right: roots[1], Files: map[string]string{}})
	}
	if err != nil {
		return fmt.Errorf("load baseline (run init for a new mirror): %w", err)
	}
	if state.Left != roots[0] || state.Right != roots[1] {
		return fmt.Errorf("metadata belongs to a different ordered pair")
	}
	out := json.NewEncoder(os.Stdout)
	switch command {
	case "sync":
		state.Files, err = mirror(roots[0], roots[1], l, r, state.Files, time.Duration(*pause)*time.Millisecond)
		if err != nil {
			return err
		}
		state.Generation++
		if err := saveBaseline(statePath, state); err != nil {
			return err
		}
		return out.Encode(struct {
			Conflicts []conflict `json:"conflicts"`
		}{Conflicts: []conflict{}})
	case "status":
		return out.Encode(struct {
			Clean bool `json:"clean"`
		}{Clean: l.matches(state.Files) && r.matches(state.Files)})
	case "verify":
		if !l.matches(state.Files) || !r.matches(state.Files) {
			return fmt.Errorf("mirror is dirty: files differ from the committed baseline")
		}
	}
	return nil
}

func loadBaseline(path string) (baseline, error) {
	var state baseline
	info, err := os.Lstat(path)
	if err != nil {
		return state, err
	}
	if !info.Mode().IsRegular() {
		return state, fmt.Errorf("not a regular metadata file: %s", path)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return state, err
	}
	if err := json.Unmarshal(data, &state); err != nil {
		return state, fmt.Errorf("invalid baseline: %w", err)
	}
	if state.Files == nil || state.Left == "" || state.Right == "" {
		return state, fmt.Errorf("incomplete baseline: %s", path)
	}
	return state, nil
}

func saveBaseline(path string, state baseline) error {
	data, err := json.Marshal(state)
	if err != nil {
		return err
	}
	return os.WriteFile(path, data, 0600)
}
