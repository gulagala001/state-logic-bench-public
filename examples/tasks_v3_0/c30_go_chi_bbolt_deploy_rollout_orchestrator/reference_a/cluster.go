package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

type clusterState struct {
	Service        string `json:"service"`
	RolloutID      string `json:"rollout_id"`
	StableVersion  string `json:"stable_version"`
	TargetVersion  string `json:"target_version"`
	Percent        int    `json:"percent"`
	Revision       int64  `json:"revision"`
	IdempotencyKey string `json:"idempotency_key"`
}

type clusterClient struct {
	base *url.URL
	http *http.Client
}

func newClusterClient(address string) (*clusterClient, error) {
	u, err := url.Parse(address)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.Fragment != "" {
		return nil, errors.New("--cluster-url must be an absolute HTTP(S) URL")
	}
	t := http.DefaultTransport.(*http.Transport).Clone()
	t.Proxy = nil
	return &clusterClient{base: u, http: &http.Client{
		Transport: t,
		Timeout:   900 * time.Millisecond,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}}, nil
}

func (c *clusterClient) endpoint(suffix string) string {
	u := *c.base
	u.RawPath = strings.TrimRight(u.EscapedPath(), "/") + suffix
	u.Path, _ = url.PathUnescape(u.RawPath)
	return u.String()
}

func (c *clusterClient) state(ctx context.Context, service string) (clusterState, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.endpoint("/state/"+url.PathEscape(service)), nil)
	if err != nil {
		return clusterState{}, err
	}
	req.Header.Set("Accept", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return clusterState{}, err
	}
	defer resp.Body.Close()
	if !successful(resp.StatusCode) {
		return clusterState{}, fmt.Errorf("cluster state for %q: HTTP %d", service, resp.StatusCode)
	}
	// Presence matters: an empty or partial response is not evidence that a
	// service is untouched. Empty version or ID strings can be valid values.
	var wire struct {
		Service        *string `json:"service"`
		RolloutID      *string `json:"rollout_id"`
		StableVersion  *string `json:"stable_version"`
		TargetVersion  *string `json:"target_version"`
		Percent        *int    `json:"percent"`
		Revision       *int64  `json:"revision"`
		IdempotencyKey *string `json:"idempotency_key"`
	}
	d := json.NewDecoder(io.LimitReader(resp.Body, 2<<20))
	if err := d.Decode(&wire); err != nil {
		return clusterState{}, fmt.Errorf("decode cluster state for %q: %w", service, err)
	}
	if d.Decode(new(any)) != io.EOF || wire.Service == nil || *wire.Service != service || wire.RolloutID == nil ||
		wire.StableVersion == nil || wire.TargetVersion == nil || wire.Percent == nil || *wire.Percent < 0 ||
		*wire.Percent > 100 || wire.Revision == nil || *wire.Revision < 0 || wire.IdempotencyKey == nil {
		return clusterState{}, fmt.Errorf("invalid cluster state for %q", service)
	}
	return clusterState{
		Service: *wire.Service, RolloutID: *wire.RolloutID, StableVersion: *wire.StableVersion,
		TargetVersion: *wire.TargetVersion, Percent: *wire.Percent, Revision: *wire.Revision,
		IdempotencyKey: *wire.IdempotencyKey,
	}, nil
}

func successful(code int) bool { return code >= 200 && code < 300 }

// apply returns whether a failure is known to be a rejection before commit.
// A network error (including a lost response) establishes no such thing.
func (c *clusterClient) apply(ctx context.Context, effect clusterState) (rejected bool, err error) {
	body, err := json.Marshal(effect)
	if err != nil {
		return false, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.endpoint("/apply"), bytes.NewReader(body))
	if err != nil {
		return false, err
	}
	req.Header.Set("Content-Type", "application/json")
	// The key travels in JSON only. Do not let the transport automatically
	// replay a possibly delivered POST using an Idempotency-Key HTTP header.
	resp, err := c.http.Do(req)
	if err != nil {
		return false, err
	}
	defer resp.Body.Close()
	if !successful(resp.StatusCode) {
		return resp.StatusCode == http.StatusServiceUnavailable, fmt.Errorf("cluster apply for %q: HTTP %d", effect.Service, resp.StatusCode)
	}
	return false, nil
}
