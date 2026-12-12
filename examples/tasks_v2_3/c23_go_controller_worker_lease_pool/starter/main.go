package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"
)

// POOL_ADDR is host:port, for both listening and connecting. POOL_DIR is
// controller state; POOL_LEASE_MS sets its positive lease duration in ms.
// The process that communicates with the sink uses POOL_SINK_URL as its base URL.
const usage = `usage: pool controller | worker WORKER QUEUE | submit ID TENANT QUEUE PAYLOAD WORK_MS | get ID | cancel ID`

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
	command, params := args[0], args[1:]
	arity := map[string]int{"controller": 0, "worker": 2, "submit": 5, "get": 1, "cancel": 1}
	if n, ok := arity[command]; !ok || n != len(params) {
		return errors.New(usage)
	}
	addr := os.Getenv("POOL_ADDR")
	if addr == "" {
		return errors.New("set POOL_ADDR to host:port")
	}
	switch command {
	case "controller":
		dir := os.Getenv("POOL_DIR")
		if dir == "" {
			return errors.New("set POOL_DIR to the controller state directory")
		}
		lease := 3 * time.Second
		if raw := os.Getenv("POOL_LEASE_MS"); raw != "" {
			n, err := strconv.ParseInt(raw, 10, 64)
			if err != nil || n <= 0 || n > maxDurationMS {
				return errors.New("POOL_LEASE_MS must be a positive duration in milliseconds")
			}
			lease = time.Duration(n) * time.Millisecond
		}
		c, err := openController(dir, lease)
		if err != nil {
			return err
		}
		return http.ListenAndServe(addr, c.routes())
	case "worker":
		base := os.Getenv("POOL_SINK_URL")
		if base == "" || strings.TrimSpace(params[0]) == "" || strings.TrimSpace(params[1]) == "" {
			return errors.New("worker needs WORKER, QUEUE and POOL_SINK_URL")
		}
		return runWorker(controllerURL(addr), params[0], params[1], base)
	default:
		return admin(controllerURL(addr), command, params)
	}
}

func controllerURL(addr string) string { return "http://" + addr }

// Admin commands print one flat job JSON object on success and exit nonzero
// on error. Only the controller owns POOL_DIR; admin commands use HTTP.
func admin(base, command string, params []string) error {
	var method, path string
	var body any
	switch command {
	case "submit":
		workMS, err := strconv.ParseInt(params[4], 10, 64)
		if err != nil {
			return errors.New("WORK_MS must be an integer")
		}
		input := jobInput{ID: params[0], Tenant: params[1], Queue: params[2], Payload: params[3], WorkMS: workMS}
		if err := input.validate(); err != nil {
			return err
		}
		method, path, body = http.MethodPost, "/jobs", input
	case "get", "cancel":
		if strings.TrimSpace(params[0]) == "" {
			return errors.New("supply a job ID")
		}
		method, path = http.MethodGet, "/jobs/"+idSegment(params[0])
		if command == "cancel" {
			method, path = http.MethodPost, path+"/cancel"
		}
	}
	var out job
	if _, err := requestJSON(newHTTPClient(), method, base+path, body, &out); err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(out)
}
