package main

import "sync"

// One topic ledger owns the payload for each sequence. A record stays on the
// ledger while it is in retained history or has an outstanding live admission.
// Subscribers record only which sequence ranges they were admitted to receive.
type ledgerRecord struct {
	payload    string
	admissions int
}

type topicLedger struct {
	name           string
	head           uint64
	expiredThrough uint64
	entries        map[uint64]ledgerRecord
	live           map[*ledgerSubscription]struct{}
}

func (t *topicLedger) releaseAdmission(seq uint64) string {
	record := t.entries[seq]
	record.admissions--
	if record.admissions == 0 && seq <= t.expiredThrough {
		delete(t.entries, seq)
	} else {
		t.entries[seq] = record
	}
	return record.payload
}

// Consecutive admissions coalesce into a run. Only gaps between pending
// admissions need extra nodes, and the first run lives inline.
type admissionRun struct {
	first, last uint64
	next        *admissionRun
}

type admissionRuns struct {
	first admissionRun
	tail  *admissionRun // May point to first; the owning subscription is never copied.
	count int
}

func (q *admissionRuns) append(seq uint64) {
	switch {
	case q.tail == nil:
		q.first = admissionRun{first: seq, last: seq}
		q.tail = &q.first
	case q.tail.last == seq-1:
		q.tail.last = seq
	default:
		next := &admissionRun{first: seq, last: seq}
		q.tail.next = next
		q.tail = next
	}
	q.count++
}

func (q *admissionRuns) pop() uint64 {
	seq := q.first.first
	switch {
	case seq < q.first.last:
		q.first.first++
	case q.first.next != nil:
		next := q.first.next
		q.first = *next
		if q.tail == next {
			q.tail = &q.first
		}
	default:
		q.tail = nil
	}
	q.count--
	return seq
}

type ledgerSubscription struct {
	topic       *topicLedger
	ready       admissionRuns
	capacity    int
	evictOldest bool
	cursor      uint64
	dropped     uint64
	overflowGap bool
	replaying   bool
}

func (s *ledgerSubscription) clearAdmissions() {
	for s.ready.count > 0 {
		s.topic.releaseAdmission(s.ready.pop())
	}
}

// The eviction watermark only advances and a replay cursor cannot move once
// expired, so this predicate is a sticky resync state until explicit replay.
// It requires no per-reader invalidation work on publish.
func (s *ledgerSubscription) needsResync() bool {
	return s.replaying && s.cursor < s.topic.expiredThrough
}

type ledgerRouter struct {
	transaction sync.Mutex
	closed      bool
	retention   uint64
	byTopic     map[string]*topicLedger
	byID        map[string]*ledgerSubscription
}

func NewRouter(cfg Config) Router {
	return &ledgerRouter{
		retention: uint64(cfg.Retention),
		byTopic:   make(map[string]*topicLedger),
		byID:      make(map[string]*ledgerSubscription),
	}
}

func (r *ledgerRouter) Apply(c Command) Result {
	// Each command commits both its ledger and registry changes before any
	// other command can observe them. Nothing waits for a consumer to poll.
	r.transaction.Lock()
	defer r.transaction.Unlock()

	if r.closed && (c.Op == "publish" || c.Op == "subscribe" || c.Op == "replay") {
		return Result{Code: "closed"}
	}
	switch c.Op {
	case "publish":
		return r.publish(c.Topic, c.Payload)
	case "subscribe":
		return r.subscribe(c)
	case "close":
		r.closed = true
		return Result{Code: "ok"}
	case "inspect":
		if c.ID == "" {
			return Result{Code: "ok", Subscribers: len(r.byID)}
		}
	}

	s := r.byID[c.ID]
	if s == nil {
		return Result{Code: "missing"}
	}
	switch c.Op {
	case "inspect":
		return Result{Code: "ok", Status: &Status{
			Cursor: s.cursor, Pending: s.ready.count, Dropped: s.dropped,
			Gap: s.overflowGap || s.needsResync(),
		}}
	case "poll":
		return r.poll(s)
	case "replay":
		return s.replay(c.AfterSeq)
	case "unsubscribe":
		s.clearAdmissions()
		delete(r.byID, c.ID)
		t := s.topic
		delete(t.live, s)
		// With no publications, no subscriber could be in catch-up.
		if t.head == 0 && len(t.live) == 0 {
			delete(r.byTopic, t.name)
		}
		return Result{Code: "ok"}
	}
	return Result{}
}

func (r *ledgerRouter) topic(name string) *topicLedger {
	t := r.byTopic[name]
	if t == nil {
		t = &topicLedger{
			name:    name,
			entries: make(map[uint64]ledgerRecord),
			live:    make(map[*ledgerSubscription]struct{}),
		}
		r.byTopic[name] = t
	}
	return t
}

func ledgerDelivery(seq uint64, payload string) Result {
	return Result{Code: "ok", Message: &Message{Seq: seq, Payload: payload}}
}

func (r *ledgerRouter) publish(topic, payload string) Result {
	t := r.topic(topic)
	t.head++
	seq := t.head
	if seq > r.retention {
		t.expiredThrough = seq - r.retention
		if t.entries[t.expiredThrough].admissions == 0 {
			delete(t.entries, t.expiredThrough)
		}
	}

	record := ledgerRecord{payload: payload}
	for s := range t.live {
		if s.ready.count == s.capacity {
			s.dropped++
			s.overflowGap = true
			if !s.evictOldest {
				continue
			}
			t.releaseAdmission(s.ready.pop())
		}
		s.ready.append(seq)
		record.admissions++
	}
	t.entries[seq] = record
	return ledgerDelivery(seq, payload)
}

func (r *ledgerRouter) subscribe(c Command) Result {
	if r.byID[c.ID] != nil {
		return Result{Code: "exists"}
	}
	t := r.topic(c.Topic)
	s := &ledgerSubscription{
		topic: t, capacity: c.Capacity, evictOldest: c.Policy == "drop_oldest", cursor: t.head,
	}
	r.byID[c.ID] = s
	t.live[s] = struct{}{}
	return Result{Code: "ok"}
}

func (s *ledgerSubscription) replay(after uint64) Result {
	cursor := max(s.cursor, after)
	t := s.topic
	if cursor > t.head {
		return Result{Code: "invalid_cursor"}
	}
	if cursor < t.expiredThrough {
		return Result{Code: "resync_required"}
	}

	s.clearAdmissions()
	s.cursor = cursor
	s.overflowGap = false
	s.replaying = cursor < t.head
	if s.replaying {
		delete(t.live, s)
	} else {
		t.live[s] = struct{}{}
	}
	return Result{Code: "ok"}
}

func (r *ledgerRouter) poll(s *ledgerSubscription) Result {
	t := s.topic
	if s.replaying {
		if s.needsResync() {
			return Result{Code: "resync_required"}
		}
		s.cursor++
		if s.cursor == t.head {
			s.replaying = false
			t.live[s] = struct{}{}
		}
		return ledgerDelivery(s.cursor, t.entries[s.cursor].payload)
	}
	if s.ready.count > 0 {
		s.cursor = s.ready.pop()
		return ledgerDelivery(s.cursor, t.releaseAdmission(s.cursor))
	}
	if r.closed {
		return Result{Code: "closed"}
	}
	return Result{Code: "empty"}
}
