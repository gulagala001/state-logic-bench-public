package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"math"
	"os"
	"path/filepath"
	"time"
)

const usage = "usage: mirror-sync --left DIR --right DIR --meta DIR [--debug-pause-ms N] {init|sync|status|verify}"

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "mirror-sync:", err)
		os.Exit(1)
	}
}

func run(args []string) error {
	flags := flag.NewFlagSet("mirror-sync", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	left := flags.String("left", "", "left directory")
	right := flags.String("right", "", "right directory")
	meta := flags.String("meta", "", "metadata directory")
	pause := flags.Int64("debug-pause-ms", 0, "test pause per write phase")
	if err := flags.Parse(args); err != nil {
		return fmt.Errorf("%w; %s", err, usage)
	}
	if flags.NArg() != 1 || *left == "" || *right == "" || *meta == "" {
		return errors.New(usage)
	}
	command := flags.Arg(0)
	switch command {
	case "init", "sync", "status", "verify":
	default:
		return fmt.Errorf("unknown command %q; %s", command, usage)
	}
	if *pause < 0 || *pause > math.MaxInt64/int64(time.Millisecond) {
		return errors.New("--debug-pause-ms must be a nonnegative representable duration")
	}
	pauseTime := time.Duration(*pause) * time.Millisecond
	var absolute [3]string
	labels := [...]string{"left", "right", "meta"}
	for i, path := range [...]string{*left, *right, *meta} {
		var err error
		absolute[i], err = filepath.Abs(path)
		if err != nil {
			return fmt.Errorf("resolve %s directory: %w", labels[i], err)
		}
	}
	var anchors [3]anchor
	for i, name := range absolute {
		var err error
		anchors[i], err = openAnchor(name)
		if err != nil {
			return fmt.Errorf("invalid %s directory %q: %w", labels[i], name, err)
		}
		defer anchors[i].Close()
		for n := 0; n < i; n++ {
			if anchors[i].line[anchors[n].id] || anchors[n].line[anchors[i].id] {
				return fmt.Errorf("%s and %s directories overlap", labels[n], labels[i])
			}
		}
	}
	if command == "status" {
		clean, err := execute(command, pauseTime, anchors, nil)
		encodeErr := json.NewEncoder(os.Stdout).Encode(struct {
			Clean bool `json:"clean"`
		}{clean})
		return errors.Join(err, encodeErr)
	}
	_, err := execute(command, pauseTime, anchors, json.NewEncoder(os.Stdout))
	return err
}

func execute(command string, pause time.Duration, anchors [3]anchor, stdout *json.Encoder) (bool, error) {
	roots := [2]directory{anchors[0].directory, anchors[1].directory}
	pair := [2]identity{anchors[0].id, anchors[1].id}
	s := store{meta: anchors[2].directory}
	lock, err := lockMeta(s.meta)
	if err != nil {
		return false, err
	}
	defer lock.Close()
	st, err := s.load()
	if errors.Is(err, fs.ErrNotExist) {
		if command != "init" {
			return false, errors.New("no committed baseline; run init with this ordered pair first")
		}
		st = &state{Version: 1, Pair: pair, Committed: manifest{Entries: map[string]record{}}}
		if _, err := inspectPair(roots, nil); err != nil {
			return false, err
		}
		if err = s.openObjects(true); err != nil {
			return false, err
		}
		defer s.objects.Close()
		return false, s.save(st, nil)
	}
	if err != nil {
		return false, fmt.Errorf("read committed baseline: %w", err)
	}
	if st.Pair != pair {
		return false, errors.New("metadata is bound to a different ordered pair of directories")
	}
	if err = s.openObjects(false); err != nil {
		return false, err
	}
	defer s.objects.Close()
	views, err := inspectPair(roots, st.Pending)
	if err != nil {
		return false, err
	}
	if err = s.checkObjects(st.Committed); err != nil {
		return false, err
	}
	switch command {
	case "init":
		return false, nil
	case "status", "verify":
		clean := st.Pending == nil && matches(st.Committed, views[0]) && matches(st.Committed, views[1])
		if command == "verify" && !clean {
			if st.Pending != nil {
				return false, errors.New("prepared transaction is not committed; run sync to recover")
			}
			return false, errors.New("directories differ from the committed baseline; run sync")
		}
		return clean, nil
	case "sync":
		conflicts, err := s.synchronize(st, roots, views, pause)
		if err != nil {
			return false, err
		}
		return true, stdout.Encode(struct {
			Conflicts []conflict `json:"conflicts"`
		}{conflicts})
	default:
		panic("unreachable: validated command")
	}
}

func inspectPair(roots [2]directory, pending *prepared) ([2]view, error) {
	var views [2]view
	for i, root := range roots {
		v, err := inspect(root, pending)
		if err != nil {
			return views, fmt.Errorf("scan %s tree: %w", [...]string{"left", "right"}[i], err)
		}
		views[i] = v
	}
	return views, nil
}

func (s store) synchronize(st *state, roots [2]directory, views [2]view, pause time.Duration) ([]conflict, error) {
	p := st.Pending
	fresh := p == nil
	if fresh {
		m, conflicts, changed, err := merge(st.Committed, views)
		if err != nil {
			return nil, err
		}
		if !changed {
			return conflicts, nil
		}
		scratch, err := scratchName(views)
		if err != nil {
			return nil, err
		}
		p = &prepared{Desired: m, Scratch: scratch, Conflicts: conflicts}
	}
	for i, v := range views {
		if err := checkProjection(roots[i], p.Desired, v); err != nil {
			return nil, fmt.Errorf("project onto %s tree: %w", [...]string{"left", "right"}[i], err)
		}
	}

	// A metadata-only adoption/deletion does not get a hook. os.Stderr is an
	// unbuffered *os.File: each marker is one write, including its newline.
	var staged func()
	if pause > 0 && (!matches(p.Desired, views[0]) || !matches(p.Desired, views[1])) {
		staged = func() {
			fmt.Fprintln(os.Stderr, "mirror-sync: write paused")
			time.Sleep(pause)
		}
	}
	if fresh {
		sources := make(map[string]source)
		for i, v := range views {
			for path, hash := range v.files {
				sources[hash] = source{roots[i], path}
			}
		}
		if err := s.ensureObjects(p.Desired, sources); err != nil {
			return nil, err
		}
		st.Pending = p
		if err := s.save(st, staged); err != nil {
			return nil, fmt.Errorf("prepare desired manifest: %w", err)
		}
	} else {
		if err := s.checkObjects(p.Desired); err != nil {
			return nil, fmt.Errorf("recover prepared manifest: %w", err)
		}
		if staged != nil {
			// Reaffirm the same durable intent in an atomic metadata window
			// when exercising the hook on an interrupted publication.
			if err := s.save(st, staged); err != nil {
				return nil, fmt.Errorf("reaffirm prepared manifest: %w", err)
			}
		}
	}

	published := false
	onPublish := func() {
		if !published && pause > 0 {
			fmt.Fprintln(os.Stderr, "mirror-sync: publish paused")
			time.Sleep(pause)
		}
		published = true
	}
	for i, root := range roots {
		if err := s.materialize(root, &views[i], p, onPublish); err != nil {
			return nil, fmt.Errorf("materialize %s tree: %w", [...]string{"left", "right"}[i], err)
		}
		if !fresh {
			if err := syncDirectories(root, views[i]); err != nil {
				return nil, err
			}
		}
	}
	st.Committed, st.Pending = p.Desired, nil
	if err := s.save(st, nil); err != nil {
		return nil, fmt.Errorf("commit desired manifest: %w", err)
	}
	return p.Conflicts, nil
}
