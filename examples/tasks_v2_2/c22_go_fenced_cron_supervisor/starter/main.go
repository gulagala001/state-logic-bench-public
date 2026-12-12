package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
)

type options struct {
	command, state, job, worker           string
	now, interval, ttl, run, token, pause int64
	forbid, pauseSet                      bool
}

func parse(args []string) (options, error) {
	var o options
	if len(args) == 0 {
		return o, errors.New("usage: supervisor <register|tick|acquire|heartbeat|complete|fail|inspect|verify> --state DIR [options]")
	}
	o.command = args[0]
	fs := flag.NewFlagSet(o.command, flag.ContinueOnError)
	fs.StringVar(&o.state, "state", "", "shared state directory")
	switch o.command {
	case "register", "tick", "acquire", "heartbeat", "complete", "fail":
		fs.Int64Var(&o.now, "now-ms", -1, "current time in milliseconds")
		fs.Int64Var(&o.pause, "debug-pause-ms", 0, "pause during a write for crash testing")
	case "inspect", "verify":
	default:
		return o, fmt.Errorf("unknown command %q", o.command)
	}
	switch o.command {
	case "register", "acquire", "heartbeat", "complete", "fail", "inspect":
		fs.StringVar(&o.job, "job-id", "", "job identifier")
	}
	switch o.command {
	case "register":
		fs.Int64Var(&o.interval, "interval-ms", 0, "time between scheduled runs")
		fs.Int64Var(&o.ttl, "lease-ttl-ms", 0, "time until a lease expires")
		fs.BoolVar(&o.forbid, "forbid-overlap", true, "finish older runs first")
	case "acquire", "heartbeat", "complete", "fail":
		fs.Int64Var(&o.run, "run-id", -1, "scheduled time of the run")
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
	if fs.NArg() != 0 || o.state == "" {
		return o, errors.New("provide --state DIR and no positional arguments")
	}
	if o.pause < 0 || (o.command != "inspect" && o.command != "verify" && o.now < 0) {
		return o, errors.New("invalid time")
	}
	return o, nil
}

func main() {
	o, err := parse(os.Args[1:])
	if err == nil {
		var result any
		result, err = serve(o)
		if err == nil {
			err = json.NewEncoder(os.Stdout).Encode(result)
		}
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
