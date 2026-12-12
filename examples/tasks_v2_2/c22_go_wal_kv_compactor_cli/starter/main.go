package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"time"
)

func run() error {
	root := flag.String("dir", "", "store directory")
	limit := flag.Int64("segment-bytes", 1<<20, "rollover size in bytes")
	stage := flag.String("debug-pause", "", "locked, append, compact-data, compact-publish or compact-reclaim")
	millis := flag.Int("debug-pause-ms", 0, "debug pause duration in milliseconds")
	flag.Usage = func() {
		fmt.Fprintln(os.Stderr, "Usage: wal-kv --dir PATH [flags] put KEY VALUE | del KEY | get KEY | list | compact | stats | verify")
		fmt.Fprintln(os.Stderr, "get returns a JSON string; list a JSON object; stats counts segments and live_keys; verify reports healthy.")
		flag.PrintDefaults()
	}
	flag.Parse()
	args := flag.Args()
	if *root == "" || *limit <= 0 || *millis < 0 || len(args) == 0 {
		return errors.New("specify a directory and command (see -help)")
	}
	arity := map[string]int{"put": 2, "del": 1, "get": 1, "list": 0, "compact": 0, "stats": 0, "verify": 0}
	if n, ok := arity[args[0]]; !ok || len(args) != n+1 || (n > 0 && args[1] == "") {
		return errors.New("invalid command or operands (see -help)")
	}
	if err := os.MkdirAll(*root, 0700); err != nil {
		return err
	}
	pause := func(at string) {
		if at == *stage && *millis > 0 {
			fmt.Fprintln(os.Stderr, "paused", at)
			time.Sleep(time.Duration(*millis) * time.Millisecond)
		}
	}
	pause("locked")
	s, err := openStore(*root, *limit, pause)
	if err != nil {
		return err
	}
	out := json.NewEncoder(os.Stdout)
	switch args[0] {
	case "put":
		return s.append(record{Key: args[1], Value: args[2]})
	case "del":
		return s.append(record{Key: args[1], Deleted: true})
	case "compact":
		return s.compact()
	}
	values, err := s.replay(false)
	if err != nil {
		return err
	}
	switch args[0] {
	case "get":
		v, ok := values[args[1]]
		if !ok {
			return fmt.Errorf("no such key: %q", args[1])
		}
		return out.Encode(v)
	case "list":
		return out.Encode(values)
	case "stats":
		return out.Encode(map[string]int{"segments": len(s.segments), "live_keys": len(values)})
	default:
		return out.Encode(map[string]bool{"healthy": true})
	}
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
