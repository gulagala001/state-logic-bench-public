package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"
)

func main() {
	if err := run(os.Args[1:]); err != nil && !errors.Is(err, flag.ErrHelp) {
		log.Print(err)
		os.Exit(1)
	}
}

func run(args []string) error {
	flags := flag.NewFlagSet("rollout-orchestrator", flag.ContinueOnError)
	port := flags.Int("port", 8080, "loopback listen port")
	dir := flags.String("data-dir", "./data", "durable journal directory")
	clusterURL := flags.String("cluster-url", "", "cluster applier base URL")
	if err := flags.Parse(args); err != nil {
		return err
	}
	if *port < 0 || *port > 65535 || *dir == "" || flags.NArg() != 0 {
		return errors.New("expected --port, --data-dir, and --cluster-url")
	}
	base, err := url.Parse(*clusterURL)
	if err != nil || (base.Scheme != "http" && base.Scheme != "https") || base.Host == "" ||
		base.RawQuery != "" || base.ForceQuery || base.Fragment != "" {
		return errors.New("--cluster-url must be an HTTP(S) base URL")
	}
	j, err := openJournal(*dir)
	if err != nil {
		return fmt.Errorf("open journal: %w", err)
	}
	defer j.db.Close()
	ln, err := net.Listen("tcp4", net.JoinHostPort("127.0.0.1", strconv.Itoa(*port)))
	if err != nil {
		return err
	}
	defer ln.Close()
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	r := &reconciler{journal: j, cluster: newClusterClient(base), wake: make(chan struct{}, 1)}
	workerDone := make(chan struct{})
	go func() {
		defer close(workerDone)
		r.run(ctx)
	}()
	server := &http.Server{
		Handler:           api{journal: j, wakeup: r.notify}.routes(),
		ReadHeaderTimeout: 3 * time.Second,
		ReadTimeout:       5 * time.Second,
		WriteTimeout:      5 * time.Second,
		IdleTimeout:       30 * time.Second,
	}
	serveDone := make(chan error, 1)
	go func() { serveDone <- server.Serve(ln) }()
	select {
	case err = <-serveDone:
		stop()
	case <-ctx.Done():
	}
	shutdownCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	if closeErr := server.Shutdown(shutdownCtx); closeErr != nil {
		_ = server.Close()
	}
	cancel()
	<-workerDone
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}
