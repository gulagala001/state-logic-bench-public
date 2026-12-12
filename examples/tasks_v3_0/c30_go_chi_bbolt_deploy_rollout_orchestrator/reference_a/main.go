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
	"syscall"
	"time"
)

func main() {
	port := flag.Int("port", 8080, "HTTP port on 127.0.0.1")
	dir := flag.String("data-dir", "./data", "directory for rollout state")
	clusterURL := flag.String("cluster-url", "", "cluster applier base URL")
	flag.Parse()
	if err := serve(*port, *dir, *clusterURL); err != nil {
		log.Fatal(err)
	}
}

func serve(port int, dir, clusterURL string) error {
	cluster, err := newClusterClient(clusterURL)
	if err != nil {
		return err
	}
	defer cluster.http.CloseIdleConnections()
	s, err := openStore(dir)
	if err != nil {
		return err
	}
	defer s.db.Close()

	listener, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", port))
	if err != nil {
		return err
	}
	defer listener.Close()
	o := &orchestrator{store: s, cluster: cluster}
	server := &http.Server{
		Handler: o.routes(), ReadHeaderTimeout: 3 * time.Second,
		ReadTimeout: 10 * time.Second, IdleTimeout: 30 * time.Second,
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	swept := make(chan struct{})
	go func() {
		defer close(swept)
		o.sweep(ctx)
	}()
	defer func() {
		stop()
		<-swept
	}()

	exit := make(chan error, 1)
	go func() { exit <- server.Serve(listener) }()
	select {
	case err := <-exit:
		return err
	case <-ctx.Done():
		deadline, cancel := context.WithTimeout(context.Background(), 4*time.Second)
		defer cancel()
		if err := server.Shutdown(deadline); err != nil {
			_ = server.Close()
			return err
		}
		if err := <-exit; !errors.Is(err, http.ErrServerClosed) {
			return err
		}
		return nil
	}
}
