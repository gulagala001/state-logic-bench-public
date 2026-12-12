// webhook-router is a single-host service for trusted operators. Keep serve
// and its workers on a local filesystem with flock, atomic rename and fsync,
// and use a consistent wall clock with the receiver for absolute lease fences.
// The admin API has no authentication or outbound URL allowlist; protect it
// behind an authenticated boundary and restrict egress before exposing it.
// Snapshot I/O scales with retained history; there is no automatic retention.
// Exactly-once effects rely on the cooperative receiver contract, not HTTP alone.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"
)

const usage = "usage: webhook-router serve --addr HOST:PORT --data DIR | worker --data DIR --id NAME"

func main() {
	if err := run(os.Args[1:]); err != nil && !errors.Is(err, flag.ErrHelp) {
		log.Print(err)
		os.Exit(1)
	}
}

func run(args []string) error {
	if len(args) == 0 {
		return errors.New(usage)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	flags := flag.NewFlagSet(args[0], flag.ContinueOnError)
	var addr, id string
	data := flags.String("data", "", "shared durable directory")
	switch args[0] {
	case "serve":
		flags.StringVar(&addr, "addr", "", "HTTP listen address")
	case "worker":
		flags.StringVar(&id, "id", "", "worker identifier")
	default:
		return errors.New(usage)
	}
	if err := flags.Parse(args[1:]); err != nil {
		return err
	}
	if *data == "" || flags.NArg() != 0 || (args[0] == "worker" && strings.TrimSpace(id) == "") || (args[0] == "serve" && addr == "") {
		return errors.New(usage)
	}
	s, err := openStore(*data)
	if err != nil {
		return fmt.Errorf("open data directory: %w", err)
	}
	if args[0] == "worker" {
		runWorker(ctx, s, id)
		return nil
	}
	return runServer(ctx, addr, s)
}

func runServer(ctx context.Context, addr string, s *store) error {
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return err
	}
	defer ln.Close()
	srv := http.Server{
		Handler:           api{storage: s},
		ReadHeaderTimeout: 3 * time.Second,
		ReadTimeout:       5 * time.Second,
		WriteTimeout:      5 * time.Second,
		IdleTimeout:       30 * time.Second,
		MaxHeaderBytes:    32 << 10,
	}
	result := make(chan error, 1)
	go func() { result <- srv.Serve(ln) }()
	select {
	case err := <-result:
		return err
	case <-ctx.Done():
		shutdown, stop := context.WithTimeout(context.Background(), 2*time.Second)
		defer stop()
		if err := srv.Shutdown(shutdown); err != nil {
			_ = srv.Close()
			return err
		}
		return nil
	}
}
