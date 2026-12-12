package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"time"
	"unicode/utf8"
)

const usage = "usage: wal-kv --dir PATH [flags] put KEY VALUE | del KEY | get KEY | list | stats | verify | compact"
const help = usage + `

  --segment-bytes N    rollover size for new writes (default 1048576)
  --debug-pause STAGE  locked, append, compact-data, compact-publish, or compact-reclaim
  --debug-pause-ms N   duration of the selected pause

get returns a JSON string. list, stats, and verify return JSON objects.
put, del, and compact produce no output on success.`

type debugPause struct {
	stage    string
	duration time.Duration
}

func (p debugPause) wait(at string) {
	if p.stage == at {
		fmt.Fprintf(os.Stderr, "paused %s\n", at)
		time.Sleep(p.duration)
	}
}

func run(args []string) error {
	flags := flag.NewFlagSet("wal-kv", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	root := flags.String("dir", "", "store directory")
	limit := flags.Int64("segment-bytes", 1<<20, "rollover size in bytes")
	stage := flags.String("debug-pause", "", "stage at which to pause")
	millis := flags.Int64("debug-pause-ms", 0, "pause duration in milliseconds")
	if err := flags.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			_, err := fmt.Fprintln(os.Stdout, help)
			return err
		}
		return fmt.Errorf("%w; %s", err, usage)
	}
	if *root == "" {
		return fmt.Errorf("--dir is required; %s", usage)
	}
	if *limit <= 0 {
		return errors.New("--segment-bytes must be positive")
	}
	if *millis < 0 || *millis > math.MaxInt64/int64(time.Millisecond) {
		return errors.New("--debug-pause-ms is out of range")
	}
	operands := flags.Args()
	if len(operands) == 0 {
		return errors.New(usage)
	}
	command, operands := operands[0], operands[1:]
	arity := map[string]int{"put": 2, "del": 1, "get": 1, "list": 0, "stats": 0, "verify": 0, "compact": 0}
	want, ok := arity[command]
	if !ok || len(operands) != want {
		return fmt.Errorf("invalid command or operands for %q; %s", command, usage)
	}
	if want > 0 && operands[0] == "" {
		return errors.New("key must not be empty")
	}
	for _, arg := range operands {
		if !utf8.ValidString(arg) {
			return errors.New("keys and values must be valid UTF-8")
		}
	}
	switch *stage {
	case "":
		if *millis != 0 {
			return errors.New("--debug-pause-ms requires --debug-pause")
		}
	case "locked", "append":
		if command != "put" && command != "del" {
			return fmt.Errorf("debug stage %q requires put or del", *stage)
		}
	case "compact-data", "compact-publish", "compact-reclaim":
		if command != "compact" {
			return fmt.Errorf("debug stage %q requires compact", *stage)
		}
	default:
		return fmt.Errorf("unknown debug pause stage %q", *stage)
	}
	pause := debugPause{*stage, time.Duration(*millis) * time.Millisecond}

	path, err := filepath.Abs(*root)
	if err != nil {
		return err
	}
	if err := ensureDirectory(path); err != nil {
		return fmt.Errorf("create store directory: %w", err)
	}

	exclusive := command == "put" || command == "del" || command == "compact"
	for {
		err := execute(path, command, operands, *limit, pause, exclusive)
		if !exclusive && errors.Is(err, errNeedsExclusive) {
			// Release the shared lock before trying to acquire an exclusive
			// one. Never upgrade in place and never reuse the earlier snapshot.
			exclusive = true
			continue
		}
		return err
	}
}

func execute(root, command string, args []string, limit int64, pause debugPause, exclusive bool) error {
	guard, err := takeLock(root, exclusive)
	if err != nil {
		return fmt.Errorf("lock store: %w", err)
	}
	defer guard.Close()
	if exclusive {
		pause.wait("locked")
		// A killed publisher can leave a visible but unsynced rename.
		// Make that state durable before appending to its active segment
		// or creating WAL files that assume the manifest exists.
		if err := syncDir(root); err != nil {
			return fmt.Errorf("sync store directory: %w", err)
		}
	}

	s, err := openStore(root, exclusive)
	if err != nil {
		return err
	}
	out := json.NewEncoder(os.Stdout)
	switch command {
	case "put":
		return s.append(record{op: opPut, key: args[0], value: args[1]}, limit, pause)
	case "del":
		return s.append(record{op: opDelete, key: args[0]}, limit, pause)
	case "get":
		v, ok := s.values[args[0]]
		if !ok {
			return fmt.Errorf("no such key: %q", args[0])
		}
		return out.Encode(v)
	case "list":
		return out.Encode(s.values)
	case "stats":
		return out.Encode(map[string]int{"segments": len(s.manifest.Segments), "live_keys": len(s.values)})
	case "verify":
		return out.Encode(map[string]bool{"healthy": true})
	case "compact":
		return s.compact(pause)
	default:
		return errors.New("unknown command")
	}
}

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "wal-kv:", err)
		os.Exit(1)
	}
}
