package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"strconv"
	"unicode/utf8"
)

// Use decimal int64 flags, including for arguments with a meaningful zero.
// A negative default marks a missing required value.
type decimalFlag int64

func (v *decimalFlag) String() string { return strconv.FormatInt(int64(*v), 10) }
func (v *decimalFlag) Set(s string) error {
	n, err := strconv.ParseInt(s, 10, 64)
	if err == nil {
		*v = decimalFlag(n)
	}
	return err
}

type invocation struct {
	state string
	job   string
	pause debugPause
	c     change
}

func parse(args []string) (invocation, error) {
	if len(args) == 0 {
		return invocation{}, errors.New("a command is required")
	}
	op := args[0]
	fs := flag.NewFlagSet(op, flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	state := fs.String("state", "", "state directory")
	var jobID, worker string
	var now, interval, ttl, runID, token, pause decimalFlag
	var serial bool
	now = -1
	switch op {
	case "register":
		fs.StringVar(&jobID, "job-id", "", "job ID")
		fs.Var(&interval, "interval-ms", "schedule interval")
		fs.Var(&ttl, "lease-ttl-ms", "lease TTL")
		fs.BoolVar(&serial, "forbid-overlap", true, "only lease the oldest unfinished run")
	case "acquire", "heartbeat", "complete", "fail":
		fs.StringVar(&jobID, "job-id", "", "job ID")
		fs.StringVar(&worker, "worker", "", "worker ID")
		fs.Var(&runID, "run-id", "scheduled timestamp")
		if op != "acquire" {
			fs.Var(&token, "token", "fencing token")
		}
	case "inspect":
		fs.StringVar(&jobID, "job-id", "", "job ID")
	case "tick", "verify":
	default:
		return invocation{}, fmt.Errorf("unknown command %q", op)
	}
	mutation := op != "inspect" && op != "verify"
	if mutation {
		fs.Var(&now, "now-ms", "virtual clock")
		fs.Var(&pause, "debug-pause-ms", "pause just before publication")
	}
	if err := fs.Parse(args[1:]); err != nil {
		return invocation{}, err
	}
	if *state == "" || fs.NArg() != 0 {
		return invocation{}, errors.New("--state is required and positional arguments are not supported")
	}
	if op == "inspect" && (jobID == "" || !utf8.ValidString(jobID)) {
		return invocation{}, errors.New("a valid nonempty --job-id is required")
	}
	if pause < 0 {
		return invocation{}, errors.New("invalid debug pause")
	}
	c := change{Op: op, Now: int64(now), Job: jobID, Worker: worker,
		Interval: int64(interval), TTL: int64(ttl), Serial: serial, Run: int64(runID), Token: int64(token)}
	if mutation {
		if err := c.validate(); err != nil {
			return invocation{}, err
		}
	}
	inv := invocation{state: *state, job: jobID, pause: debugPause{ms: int64(pause)}, c: c}
	// Even an explicitly requested zero-length pause emits the marker.
	fs.Visit(func(f *flag.Flag) {
		if f.Name == "debug-pause-ms" {
			inv.pause.enabled = true
		}
	})
	return inv, nil
}

func execute(args []string) error {
	inv, err := parse(args)
	if err != nil {
		return err
	}
	log, err := openJournal(inv.state)
	if err != nil {
		return err
	}
	defer log.close()
	s, err := log.replay()
	if err != nil {
		return err
	}
	var reply any = okReply{true}
	if inv.c.Op != "inspect" && inv.c.Op != "verify" {
		// Replay is local to this process; only a committed journal entry can
		// publish these candidate changes to other processes.
		reply, err = s.apply(inv.c)
		if err != nil {
			return err
		}
		if err := log.commit(inv.c, inv.pause); err != nil {
			return err
		}
	}
	// State is now private memory and any mutation is durable. In particular,
	// a slow reader of an inspect response shouldn't hold up another writer.
	if err := log.close(); err != nil {
		return err
	}
	if inv.c.Op == "inspect" {
		j := s.jobs[inv.job]
		if j == nil {
			return fmt.Errorf("unknown job %q", inv.job)
		}
		return j.inspect(os.Stdout)
	}
	return json.NewEncoder(os.Stdout).Encode(reply)
}

func main() {
	if err := execute(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
