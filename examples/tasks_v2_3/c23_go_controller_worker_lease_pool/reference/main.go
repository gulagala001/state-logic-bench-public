package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"
)

const usage = "usage: controller | worker WORKER QUEUE | submit ID TENANT QUEUE PAYLOAD WORK_MS | get ID | cancel ID"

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
	argCount := map[string]int{"controller": 1, "worker": 3, "submit": 6, "get": 2, "cancel": 2}
	if argCount[args[0]] != len(args) {
		return errors.New(usage)
	}
	addr := os.Getenv("POOL_ADDR")
	if _, port, err := net.SplitHostPort(addr); err != nil || port == "" {
		return errors.New("set POOL_ADDR to host:port")
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if args[0] == "controller" {
		dir := os.Getenv("POOL_DIR")
		if dir == "" {
			return errors.New("set POOL_DIR to the durable state directory")
		}
		leaseMS := int64(3000)
		if value, exists := os.LookupEnv("POOL_LEASE_MS"); exists {
			v, err := strconv.ParseInt(value, 10, 64)
			if err != nil || v <= 0 || v > maxMillis {
				return errors.New("POOL_LEASE_MS must be a supported positive integer in milliseconds")
			}
			leaseMS = v
		}
		sink, err := openSink(os.Getenv("POOL_SINK_URL"))
		if err != nil {
			return fmt.Errorf("POOL_SINK_URL: %w", err)
		}
		return serve(ctx, addr, dir, sink, leaseMS)
	}

	if args[0] == "worker" {
		if !label(args[1]) || !label(args[2]) {
			return errors.New("nonblank worker and queue required")
		}
		sink, err := openSink(os.Getenv("POOL_SINK_URL"))
		if err != nil {
			return fmt.Errorf("POOL_SINK_URL: %w", err)
		}
		cl, err := newRemote("http://"+addr, time.Second)
		if err != nil {
			return err
		}
		workerProcess{cl, sink, args[1], args[2]}.run(ctx)
		return nil
	}

	cl, err := newRemote("http://"+addr, 6*time.Second)
	if err != nil {
		return err
	}
	var out Job
	switch args[0] {
	case "submit":
		ms, e := strconv.ParseInt(args[5], 10, 64)
		if e != nil {
			return errors.New("WORK_MS must be an integer in milliseconds")
		}
		x := Submission{args[1], args[2], args[3], args[4], ms}
		if e := x.validate(); e != nil {
			return e
		}
		_, err = cl.call(ctx, http.MethodPost, "/jobs", x, &out)
	case "get", "cancel":
		if !label(args[1]) {
			return errors.New("nonblank UTF-8 job ID required")
		}
		path := "/jobs/" + endpoint(args[1])
		method := http.MethodGet
		if args[0] == "cancel" {
			path += "/cancel"
			method = http.MethodPost
		}
		_, err = cl.call(ctx, method, path, nil, &out)
	}
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(out)
}

func serve(parent context.Context, addr, dir string, sink sinkClient, leaseMS int64) error {
	s, jobs, err := openStore(dir)
	if err != nil {
		return err
	}
	defer s.close()
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return err
	}
	ctx, stop := context.WithCancel(parent)
	defer stop()
	controller := newController(ctx, stop, s, jobs, sink, leaseMS)
	srv := &http.Server{Handler: controller, ReadHeaderTimeout: 3 * time.Second, ReadTimeout: 5 * time.Second,
		WriteTimeout: 8 * time.Second, IdleTimeout: 30 * time.Second, BaseContext: func(net.Listener) context.Context { return ctx }}
	shut := make(chan struct{})
	go func() {
		defer close(shut)
		<-ctx.Done()
		drain, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		if err := srv.Shutdown(drain); err != nil {
			srv.Close()
		}
	}()
	err = srv.Serve(ln)
	stop()
	<-shut
	// The canceled controller context prevents starting any new background
	// revocation, even if a lingering handler is still leaving the server.
	controller.mu.Lock()
	storageErr := controller.storageErr
	controller.mu.Unlock()
	controller.background.Wait()
	if storageErr != nil {
		return storageErr
	}
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}
