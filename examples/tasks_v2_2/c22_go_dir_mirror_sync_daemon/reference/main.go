package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"strings"
	"time"
)

type pair struct {
	paths [2]string
	roots [2]*os.File
	meta  *os.File
	pause time.Duration
}

type conflict struct {
	Path string `json:"path"`
	Copy string `json:"copy,omitempty"`
}

func (p *pair) pauseAt(phase string) {
	if p.pause > 0 {
		fmt.Fprintf(os.Stderr, "mirror-sync: %s paused\n", phase)
		time.Sleep(p.pause)
	}
}

func disjoint(paths [3]string, dirs [3]*os.File) error {
	for i, a := range dirs {
		ai, err := a.Stat()
		if err != nil {
			return err
		}
		for j, b := range paths {
			if i == j {
				continue
			}
			for {
				bi, err := os.Stat(b)
				if err != nil {
					return err
				}
				if os.SameFile(ai, bi) {
					return fmt.Errorf("roots and metadata must be disjoint")
				}
				k := strings.LastIndexByte(b, '/')
				if k <= 0 {
					break
				}
				b = b[:k]
			}
		}
	}
	return nil
}

func run(args []string) error {
	flags := flag.NewFlagSet("mirror-sync", flag.ContinueOnError)
	left := flags.String("left", "", "left directory")
	right := flags.String("right", "", "right directory")
	meta := flags.String("meta", "", "shared metadata directory")
	pause := flags.Int("debug-pause-ms", 0, "pause a writing sync at its progress markers")
	if err := flags.Parse(args); err != nil {
		return err
	}
	if flags.NArg() != 1 || *left == "" || *right == "" || *meta == "" || *pause < 0 ||
		uint64(*pause) > uint64((1<<63-1)/time.Millisecond) {
		return fmt.Errorf("usage: mirror-sync --left DIR --right DIR --meta DIR [--debug-pause-ms N] init|sync|status|verify")
	}
	command := flags.Arg(0)
	switch command {
	case "init", "sync", "status", "verify":
	default:
		return fmt.Errorf("unknown command %q", command)
	}
	var paths [3]string
	var dirs [3]*os.File
	for i, arg := range []string{*left, *right, *meta} {
		canonical, dir, err := openRoot(arg)
		if err != nil {
			return err
		}
		defer dir.Close()
		paths[i], dirs[i] = canonical, dir
	}
	if err := disjoint(paths, dirs); err != nil {
		return err
	}
	p := pair{[2]string{paths[0], paths[1]}, [2]*os.File{dirs[0], dirs[1]}, dirs[2], time.Duration(*pause) * time.Millisecond}
	lease, err := takeLock(p.meta)
	if err != nil {
		return err
	}
	defer lease.Close()
	return p.command(command)
}

func (p *pair) command(command string) error {
	current, pending, err := p.load()
	if err != nil {
		return err
	}
	if current == nil {
		if command != "init" {
			return fmt.Errorf("pair is not initialized")
		}
		if _, err := p.scan(); err != nil {
			return err
		}
		current = &snapshot{Roots: p.paths, Entries: map[string]version{}}
		return p.save(current)
	}
	switch command {
	case "init":
		return nil
	case "sync":
		conflicts, err := p.sync(current, pending)
		if err != nil {
			return err
		}
		return json.NewEncoder(os.Stdout).Encode(struct {
			Conflicts []conflict `json:"conflicts"`
		}{conflicts})
	case "status", "verify":
		views, err := p.scan()
		if err != nil {
			return err
		}
		clean := pending == nil && matches(views, current)
		if command == "status" {
			return json.NewEncoder(os.Stdout).Encode(struct {
				Clean bool `json:"clean"`
			}{clean})
		}
		if !clean {
			return fmt.Errorf("trees differ from the committed snapshot; run sync")
		}
	}
	return nil
}

func main() {
	if err := run(os.Args[1:]); err != nil {
		if err == flag.ErrHelp {
			return
		}
		fmt.Fprintln(os.Stderr, "mirror-sync:", err)
		os.Exit(1)
	}
}
