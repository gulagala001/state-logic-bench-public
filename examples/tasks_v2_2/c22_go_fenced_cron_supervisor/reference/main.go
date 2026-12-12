package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"unicode/utf8"
)

type options struct {
	command, state, job, worker           string
	now, interval, ttl, run, token, pause int64
	forbid, pauseSet                      bool
}

func parse(args []string) (options, error) {
	var o options
	if len(args) == 0 {
		return o, errors.New("usage: fenced-cron-supervisor <register|tick|acquire|heartbeat|complete|fail|inspect|verify> --state DIR [flags]")
	}
	o.command = args[0]
	fs := flag.NewFlagSet(o.command, flag.ContinueOnError)
	fs.SetOutput(io.Discard) // Report a parsing failure once, in main.
	fs.StringVar(&o.state, "state", "", "shared state directory")
	switch o.command {
	case "register", "tick", "acquire", "heartbeat", "complete", "fail":
		fs.Int64Var(&o.now, "now-ms", -1, "virtual clock in milliseconds")
		fs.Int64Var(&o.pause, "debug-pause-ms", 0, "pause before publishing for crash testing")
	case "inspect", "verify":
	default:
		return o, fmt.Errorf("unknown command %q", o.command)
	}
	switch o.command {
	case "register", "inspect", "acquire", "heartbeat", "complete", "fail":
		fs.StringVar(&o.job, "job-id", "", "job identifier")
	}
	switch o.command {
	case "register":
		fs.Int64Var(&o.interval, "interval-ms", 0, "time between runs")
		fs.Int64Var(&o.ttl, "lease-ttl-ms", 0, "lease lifetime")
		fs.BoolVar(&o.forbid, "forbid-overlap", true, "only allow the oldest unfinished run to be claimed")
	case "acquire", "heartbeat", "complete", "fail":
		fs.Int64Var(&o.run, "run-id", -1, "scheduled timestamp of the run")
		fs.StringVar(&o.worker, "worker", "", "worker identifier")
		if o.command != "acquire" {
			fs.Int64Var(&o.token, "token", 0, "fencing token from acquire")
		}
	}
	if err := fs.Parse(args[1:]); err != nil {
		return o, err
	}
	fs.Visit(func(f *flag.Flag) {
		if f.Name == "debug-pause-ms" {
			o.pauseSet = true
		}
	})
	if o.state == "" || fs.NArg() != 0 {
		return o, errors.New("provide --state DIR and no positional arguments")
	}
	if o.command != "inspect" && o.command != "verify" && o.now < 0 {
		return o, errors.New("provide a nonnegative --now-ms")
	}
	if o.pause < 0 {
		return o, errors.New("--debug-pause-ms must be nonnegative")
	}
	switch o.command {
	case "register", "inspect", "acquire", "heartbeat", "complete", "fail":
		if o.job == "" || !utf8.ValidString(o.job) {
			return o, errors.New("provide a nonempty UTF-8 --job-id")
		}
	}
	switch o.command {
	case "register":
		if o.interval <= 0 || o.ttl <= 0 {
			return o, errors.New("provide positive --interval-ms and --lease-ttl-ms")
		}
	case "acquire", "heartbeat", "complete", "fail":
		if o.run < 0 {
			return o, errors.New("provide a nonnegative --run-id")
		}
		if o.worker == "" || !utf8.ValidString(o.worker) {
			return o, errors.New("provide a nonempty UTF-8 --worker")
		}
		if o.command != "acquire" && o.token <= 0 {
			return o, errors.New("provide a positive --token")
		}
	}
	return o, nil
}

func execute(args []string, stdout io.Writer) error {
	o, err := parse(args)
	if err != nil {
		return err
	}
	result, err := serve(o)
	if err != nil {
		return err
	}
	if v, ok := result.(inspection); ok {
		return v.writeJSON(stdout)
	}
	return json.NewEncoder(stdout).Encode(result)
}

func main() {
	if err := execute(os.Args[1:], os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
