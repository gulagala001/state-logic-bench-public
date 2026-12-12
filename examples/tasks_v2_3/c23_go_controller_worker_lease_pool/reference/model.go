package main

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"math"
	"strings"
	"time"
	"unicode/utf8"
)

const (
	queued    = "queued"
	running   = "running"
	succeeded = "succeeded"
	canceled  = "canceled"
	maxMillis = int64(math.MaxInt64 / time.Millisecond)
)

type Submission struct {
	ID      string `json:"id"`
	Tenant  string `json:"tenant"`
	Queue   string `json:"queue"`
	Payload string `json:"payload"`
	WorkMS  int64  `json:"work_ms"`
}

type Job struct {
	Submission
	Status  string `json:"status"`
	Worker  string `json:"worker"`
	Result  string `json:"result"`
	Receipt string `json:"receipt"`
}

func label(s string) bool { return strings.TrimSpace(s) != "" && utf8.ValidString(s) }

func (x Submission) validate() error {
	if !label(x.ID) || !label(x.Tenant) || !label(x.Queue) {
		return errors.New("id, tenant and queue must be nonblank UTF-8 strings")
	}
	if !utf8.ValidString(x.Payload) {
		return errors.New("payload must be UTF-8")
	}
	if x.WorkMS < 0 || x.WorkMS > maxMillis {
		return errors.New("work_ms is outside the supported nonnegative range")
	}
	return nil
}

func digest(payload string) string {
	sum := sha256.Sum256([]byte(payload))
	return hex.EncodeToString(sum[:])
}

type savedJob struct {
	Job
	EnqueuedAt    int64 `json:"enqueued_at"`
	Epoch         int64 `json:"epoch"`
	LeaseUntil    int64 `json:"lease_until"`
	CancelPending bool  `json:"cancel_pending"`
}

// A cancellation intent disqualifies a job from both renewals and claims even
// before the Sink acknowledges revocation.
func (j savedJob) active() bool { return j.Status == queued || j.Status == running }

func (j savedJob) claimable(now int64) bool {
	return !j.CancelPending && (j.Status == queued || (j.Status == running && j.LeaseUntil <= now))
}

type claimRequest struct {
	Worker string `json:"worker"`
	Queue  string `json:"queue"`
}

type owner struct {
	ID     string `json:"id"`
	Worker string `json:"worker"`
	Epoch  int64  `json:"epoch"`
}

type lease struct {
	Until      int64 `json:"until"`
	DurationMS int64 `json:"duration_ms"`
}

type assignment struct {
	Submission
	Worker string `json:"worker"`
	Epoch  int64  `json:"epoch"`
	lease
}

func (a assignment) owner() owner { return owner{a.ID, a.Worker, a.Epoch} }

func (j savedJob) ownedBy(o owner, now int64) bool {
	return j.Status == running && !j.CancelPending && j.LeaseUntil > now &&
		j.Epoch == o.Epoch && j.Worker == o.Worker
}

type resultWrite struct {
	Tenant string `json:"tenant"`
	Queue  string `json:"queue"`
	Result string `json:"result"`
	Worker string `json:"worker"`
	Epoch  int64  `json:"epoch"`
}

type resultRecord struct {
	resultWrite
	ID      string `json:"id"`
	Receipt string `json:"receipt"`
}

func (r resultRecord) matches(x Submission, epoch int64) bool {
	return r.ID == x.ID && r.Tenant == x.Tenant && r.Queue == x.Queue &&
		r.Result == digest(x.Payload) && label(r.Worker) && r.Receipt != "" &&
		r.Epoch >= 0 && r.Epoch <= epoch
}

func (j *savedJob) settle(r resultRecord) {
	j.Status, j.Worker, j.Result, j.Receipt = succeeded, r.Worker, r.Result, r.Receipt
	j.LeaseUntil, j.CancelPending = 0, false
}

func (j *savedJob) cancel() {
	j.Status, j.Worker, j.LeaseUntil, j.CancelPending = canceled, "", 0, false
}

type finishRequest struct {
	owner
	Record resultRecord `json:"record"`
}

type fence struct {
	Worker string `json:"worker"`
	Epoch  int64  `json:"epoch"`
	Until  int64  `json:"valid_until"`
}
