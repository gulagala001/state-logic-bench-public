package main

import (
	"net/http"
	"strings"
)

type sinkWrite struct {
	Tenant string `json:"tenant"`
	Queue  string `json:"queue"`
	Result string `json:"result"`
	Worker string `json:"worker"`
	Epoch  int64  `json:"epoch"`
}

type sinkRecord struct {
	ID string `json:"id"`
	sinkWrite
	Receipt string `json:"receipt"`
}

type sinkFence struct {
	Worker     string `json:"worker"`
	Epoch      int64  `json:"epoch"`
	ValidUntil int64  `json:"valid_until"` // Unix milliseconds.
}

type sinkClient struct {
	base   string
	client *http.Client
}

func newSink(base string) sinkClient {
	return sinkClient{base: strings.TrimRight(base, "/"), client: newHTTPClient()}
}

// GET /results/{id} returns the authoritative latest record, or 404 if no
// result has been recorded. A 404 does not account for an earlier writer
// still authorized to commit; take the fence before relying on absence.
func (s sinkClient) lookup(id string) (*sinkRecord, error) {
	var record sinkRecord
	status, err := requestJSON(s.client, http.MethodGet, s.base+"/results/"+idSegment(id), nil, &record)
	if status == http.StatusNotFound {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &record, nil
}

// PUT /fences/{id} authorizes a worker at a monotonically increasing positive
// epoch. The same epoch can only renew the same worker with a nondecreasing
// deadline. Obsolete updates or an expired renewal are rejected with 409.
// A higher epoch with worker="" and valid_until=0 revokes authorization.
func (s sinkClient) putFence(id string, fence sinkFence) error {
	_, err := requestJSON(s.client, http.MethodPut, s.base+"/fences/"+idSegment(id), fence, nil)
	return err
}

// POST /results/{id} appends an irreversible write and returns the record
// with its stable unique receipt. Nonzero epochs must match the worker and
// epoch of a live fence, otherwise the sink returns 409. An identical replay
// under that same valid epoch returns the same receipt. Posting under a new
// valid epoch appends another write and replaces the latest record even if
// the result matches. A receipt found by lookup is already a commit, not a
// reason to POST again. Epoch zero (or omitted) is legacy, unfenced and not
// idempotent. Temporary 503s and broken connections are possible; the latter
// don't tell the caller whether the write took effect.
func (s sinkClient) post(id string, write sinkWrite) (sinkRecord, error) {
	var record sinkRecord
	_, err := requestJSON(s.client, http.MethodPost, s.base+"/results/"+idSegment(id), write, &record)
	return record, err
}
