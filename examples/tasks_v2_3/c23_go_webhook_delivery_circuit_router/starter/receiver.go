package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strings"
)

// The cooperative receiver resource is BASE/deliveries/{tenant}/{endpoint}/{id}.
// GET returns 200 with {"receipt":string} for a committed delivery. Only 404
// indicates no commit; other errors are inconclusive.
// POST includes the route identity (which the receiver verifies), payload,
// worker CLI name, and lease_until (Unix epoch milliseconds). The receiver
// rejects an expired lease with 409 at the side-effect boundary, even if the
// request arrived sooner. It atomically accepts an identity and unchanged
// payload once: a successful POST, including a live replay, returns 2xx with
// its receipt. A POST can commit and disconnect before replying. 410 means
// permanent rejection; 5xx and timeouts are retryable. Arbitrary webhooks
// need not offer this contract.
type deliveryRequest struct {
	Tenant     string `json:"tenant"`
	Endpoint   string `json:"endpoint"`
	ID         string `json:"id"`
	Payload    string `json:"payload"`
	Worker     string `json:"worker"`
	LeaseUntil int64  `json:"lease_until"`
}

type deliveryResponse struct {
	Receipt *string `json:"receipt"`
}

func receiverBase(base string) (*url.URL, error) {
	u, err := url.Parse(base)
	if err != nil {
		return nil, err
	}
	if (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.User != nil || u.Fragment != "" {
		return nil, errors.New("invalid receiver base URL")
	}
	return u, nil
}

func deliveryURL(base string, ev event) (string, error) {
	u, err := receiverBase(base)
	if err != nil {
		return "", err
	}
	path := strings.TrimSuffix(u.EscapedPath(), "/") + "/deliveries"
	for _, id := range []string{ev.Tenant, ev.Endpoint, ev.ID} {
		if !validID(id) {
			return "", errors.New("invalid receiver route identity")
		}
		path += "/" + url.PathEscape(id)
	}
	u.Path, err = url.PathUnescape(path)
	if err != nil {
		return "", err
	}
	u.RawPath = path
	return u.String(), nil
}

func postDelivery(client *http.Client, base string, ev event, worker string, until int64) (*string, int, error) {
	target, err := deliveryURL(base, ev)
	if err != nil {
		return nil, 0, err
	}
	body, err := json.Marshal(deliveryRequest{
		Tenant: ev.Tenant, Endpoint: ev.Endpoint, ID: ev.ID, Payload: ev.Payload,
		Worker: worker, LeaseUntil: until,
	})
	if err != nil {
		return nil, 0, err
	}
	resp, err := client.Post(target, "application/json", bytes.NewReader(body))
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, resp.StatusCode, fmt.Errorf("delivery returned HTTP %d", resp.StatusCode)
	}
	var result deliveryResponse
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		return nil, resp.StatusCode, err
	}
	if result.Receipt == nil {
		return nil, resp.StatusCode, errors.New("receiver did not return a receipt")
	}
	return result.Receipt, resp.StatusCode, nil
}
