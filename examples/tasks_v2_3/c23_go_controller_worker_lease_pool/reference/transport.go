package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
	"unicode/utf8"
)

const maxRequestJSON = 8 << 20
const maxResponseJSON = 64 << 20

func endpoint(id string) string {
	// Dot-only IDs are data rather than path-cleaning directives.
	if id == "." || id == ".." {
		return strings.ReplaceAll(id, ".", "%2E")
	}
	return url.PathEscape(id)
}

func readJSON(r io.Reader, limit int64, dst any) error {
	raw, err := io.ReadAll(io.LimitReader(r, limit+1))
	if err != nil {
		return err
	}
	if int64(len(raw)) > limit || !utf8.Valid(raw) {
		return fmt.Errorf("invalid JSON size or UTF-8")
	}
	return json.Unmarshal(raw, dst)
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

type httpError struct {
	Code    int
	Message string
}

func (e *httpError) Error() string { return e.Message }

func status(err error) int {
	if e, ok := err.(*httpError); ok {
		return e.Code
	}
	return http.StatusServiceUnavailable
}

func problem(code int, message string) error { return &httpError{code, message} }

// Do not follow redirects: a result POST is an irreversible operation, and
// the Sink's authoritative reads must come from that same configured origin.
type remote struct {
	base   string
	client *http.Client
}

func newRemote(base string, timeout time.Duration) (remote, error) {
	u, err := url.Parse(base)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" ||
		u.User != nil || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" {
		return remote{}, fmt.Errorf("invalid HTTP URL: %q", base)
	}
	client := &http.Client{Timeout: timeout, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	return remote{strings.TrimRight(u.String(), "/"), client}, nil
}

func (c remote) call(ctx context.Context, method, path string, input, output any) (int, error) {
	var body io.Reader
	if input != nil {
		data, err := json.Marshal(input)
		if err != nil {
			return 0, err
		}
		body = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.base+path, body)
	if err != nil {
		return 0, err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.client.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		return resp.StatusCode, problem(resp.StatusCode, fmt.Sprintf("%s %s: HTTP %d %s", method, path, resp.StatusCode, strings.TrimSpace(string(msg))))
	}
	if output != nil && resp.StatusCode != http.StatusNoContent {
		return resp.StatusCode, readJSON(resp.Body, maxResponseJSON, output)
	}
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))
	return resp.StatusCode, nil
}

type sinkClient struct{ remote }

func openSink(base string) (sinkClient, error) {
	r, err := newRemote(base, 2*time.Second)
	return sinkClient{r}, err
}

func (s sinkClient) authorize(ctx context.Context, id string, f fence) error {
	_, err := s.call(ctx, http.MethodPut, "/fences/"+endpoint(id), f, nil)
	return err
}

func (s sinkClient) lookup(ctx context.Context, id string) (resultRecord, bool, error) {
	var rec resultRecord
	code, err := s.call(ctx, http.MethodGet, "/results/"+endpoint(id), nil, &rec)
	if code == http.StatusNotFound {
		return resultRecord{}, false, nil
	}
	return rec, err == nil, err
}

func (s sinkClient) commit(ctx context.Context, id string, result resultWrite) (resultRecord, error) {
	var rec resultRecord
	_, err := s.call(ctx, http.MethodPost, "/results/"+endpoint(id), result, &rec)
	return rec, err
}

// Both daemons use context-aware sleeps so losing a lease or shutting down
// interrupts work and retry delays immediately.
func pause(ctx context.Context, d time.Duration) bool {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-t.C:
		return ctx.Err() == nil
	}
}
