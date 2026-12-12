package main

import (
	"errors"
	"flag"
	"fmt"
	"net/http"
	"os"
	"strings"
	"time"
)

const usage = `usage: router serve --addr HOST:PORT --data DIR
       router worker --data DIR --id NAME`

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func run(args []string) error {
	if len(args) == 0 {
		return errors.New(usage)
	}
	switch args[0] {
	case "serve":
		flags := flag.NewFlagSet("serve", flag.ContinueOnError)
		addr := flags.String("addr", "", "admin listen address")
		dir := flags.String("data", "", "local state directory")
		if err := flags.Parse(args[1:]); err != nil {
			return err
		}
		if *addr == "" || *dir == "" || flags.NArg() != 0 {
			return errors.New(usage)
		}
		store, err := openStore(*dir)
		if err != nil {
			return err
		}
		server := http.Server{
			Addr: *addr, Handler: routes(store), ReadHeaderTimeout: 5 * time.Second,
		}
		return server.ListenAndServe()
	case "worker":
		flags := flag.NewFlagSet("worker", flag.ContinueOnError)
		dir := flags.String("data", "", "local state directory")
		id := flags.String("id", "", "worker name sent to receivers")
		if err := flags.Parse(args[1:]); err != nil {
			return err
		}
		if *dir == "" || strings.TrimSpace(*id) == "" || flags.NArg() != 0 {
			return errors.New(usage)
		}
		store, err := openStore(*dir)
		if err != nil {
			return err
		}
		runWorker(store, *id)
		return nil
	default:
		return errors.New(usage)
	}
}
