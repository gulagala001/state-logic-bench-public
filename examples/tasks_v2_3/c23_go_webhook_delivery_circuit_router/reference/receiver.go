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

const requestTimeout = 550 * time.Millisecond

func newReceiverClient() *http.Client {
	t := http.DefaultTransport.(*http.Transport).Clone()
	t.Proxy = nil
	t.MaxIdleConnsPerHost = 8
	return &http.Client{
		Transport: t,
		Timeout:   requestTimeout,
		// In particular, never let a 307/308 turn one send into two POSTs.
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
}

func parseBase(raw string) (*url.URL, error) {
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" ||
		u.Opaque != "" || u.User != nil || strings.Contains(raw, "#") {
		return nil, errors.New("url must be an absolute HTTP(S) base URL without credentials or fragment")
	}
	return u, nil
}

func deliveryURL(base string, e Event) (string, error) {
	u, err := parseBase(base)
	if err != nil {
		return "", err
	}
	if !validID(e.Tenant) || !validID(e.Endpoint) || !validID(e.ID) {
		return "", errors.New("invalid delivery ID")
	}
	u.RawPath = strings.TrimSuffix(u.EscapedPath(), "/") + "/deliveries/" +
		url.PathEscape(e.Tenant) + "/" + url.PathEscape(e.Endpoint) + "/" + url.PathEscape(e.ID)
	u.Path, err = url.PathUnescape(u.RawPath)
	if err != nil {
		return "", err
	}
	return u.String(), nil
}

type receiverResult struct {
	code    int
	receipt *string
}

func requestDelivery(ctx context.Context, client *http.Client, method, target string, body []byte) (receiverResult, error) {
	if err := ctx.Err(); err != nil {
		return receiverResult{}, err
	}
	var reader io.Reader
	if body != nil {
		reader = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(ctx, method, target, reader)
	if err != nil {
		return receiverResult{}, err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	req.Header.Set("Accept", "application/json")
	response, err := client.Do(req)
	if err != nil {
		return receiverResult{}, err
	}
	defer response.Body.Close()

	result := receiverResult{code: response.StatusCode}
	if response.StatusCode >= 200 && response.StatusCode < 300 {
		var v struct {
			Receipt *string `json:"receipt"`
		}
		decoder := json.NewDecoder(io.LimitReader(response.Body, 64<<10))
		if err := decoder.Decode(&v); err != nil {
			return result, fmt.Errorf("invalid receiver receipt: %w", err)
		}
		if v.Receipt == nil || decoder.Decode(new(any)) != io.EOF {
			return result, errors.New("invalid receiver receipt body")
		}
		result.receipt = v.Receipt
	}
	return result, nil
}

func lookupDelivery(ctx context.Context, client *http.Client, target string) (receipt *string, absent bool) {
	r, err := requestDelivery(ctx, client, http.MethodGet, target, nil)
	if err != nil {
		return nil, false
	}
	if r.code == http.StatusOK {
		return r.receipt, false
	}
	return nil, r.code == http.StatusNotFound
}

func postDelivery(ctx context.Context, client *http.Client, target string, e Event, worker string, until int64) (receiverResult, error) {
	body, err := json.Marshal(struct {
		Tenant     string `json:"tenant"`
		Endpoint   string `json:"endpoint"`
		ID         string `json:"id"`
		Payload    string `json:"payload"`
		Worker     string `json:"worker"`
		LeaseUntil int64  `json:"lease_until"`
	}{e.Tenant, e.Endpoint, e.ID, e.Payload, worker, until})
	if err != nil {
		return receiverResult{}, err
	}
	// A worker stopped before writing its already-built request must not
	// refresh its own fence. The same absolute deadline is enforced at the
	// receiver's commit boundary if the request already crossed the network.
	ctx, cancel := context.WithDeadline(ctx, time.UnixMilli(until))
	defer cancel()
	return requestDelivery(ctx, client, http.MethodPost, target, body)
}
