package main

import "sync"

// Both live queues and retained history grow with use, not configured limits.
type messageRing struct {
	slots []Message
	first int
	size  int
}

func (q *messageRing) index(offset int) int {
	return (q.first + offset) % len(q.slots)
}

func (q *messageRing) at(offset int) Message {
	return q.slots[q.index(offset)]
}

// Callers make room before pushing. A full backing slice grows in FIFO order.
func (q *messageRing) push(m Message, limit int) {
	if q.size == len(q.slots) {
		n := 1
		if q.size > 0 {
			n = q.size + min(q.size, limit-q.size)
		}
		grown := make([]Message, n)
		nCopied := copy(grown, q.slots[q.first:])
		copy(grown[nCopied:], q.slots[:q.first])
		q.slots, q.first = grown, 0
	}
	q.slots[q.index(q.size)] = m
	q.size++
}

func (q *messageRing) pop() Message {
	m := q.slots[q.first]
	q.slots[q.first] = Message{} // Release the payload even when the ring stays allocated.
	q.first = q.index(1)
	q.size--
	return m
}

type deliveryMode uint8

const (
	live deliveryMode = iota
	catchingUp
	needsResync
)

type fanoutTopic struct {
	name        string
	head        uint64
	retained    messageRing
	subscribers map[*fanoutSubscriber]struct{}
}

func (t *fanoutTopic) oldestRetained() uint64 {
	return t.head - uint64(t.retained.size) + 1
}

type fanoutSubscriber struct {
	topic    *fanoutTopic
	capacity int
	policy   string
	mode     deliveryMode
	queue    messageRing // Only live delivery uses this queue.
	cursor   uint64
	dropped  uint64
	gap      bool
}

type fanoutRouter struct {
	mu        sync.Mutex
	closed    bool
	retention int
	topics    map[string]*fanoutTopic
	byID      map[string]*fanoutSubscriber
}

func NewRouter(cfg Config) Router {
	return &fanoutRouter{
		retention: cfg.Retention,
		topics:    make(map[string]*fanoutTopic),
		byID:      make(map[string]*fanoutSubscriber),
	}
}

func (r *fanoutRouter) Apply(c Command) Result {
	// One lock covers each complete transition; no operation waits for a consumer.
	r.mu.Lock()
	defer r.mu.Unlock()

	switch c.Op {
	case "publish", "subscribe", "replay":
		if r.closed {
			return Result{Code: "closed"}
		}
	}
	switch c.Op {
	case "publish":
		return r.publish(c)
	case "subscribe":
		return r.subscribe(c)
	case "unsubscribe":
		return r.unsubscribe(c.ID)
	case "inspect":
		return r.inspect(c.ID)
	case "poll":
		return r.poll(c.ID)
	case "replay":
		return r.replay(c.ID, c.AfterSeq)
	case "close":
		if r.closed {
			return Result{Code: "ok"}
		}
		r.closed = true
		// Empty live queues will never be filled again; keep only subscription metadata.
		for _, s := range r.byID {
			if s.queue.size == 0 {
				s.queue = messageRing{}
			}
		}
		return Result{Code: "ok"}
	}
	return Result{}
}

func (r *fanoutRouter) topic(name string) *fanoutTopic {
	t := r.topics[name]
	if t == nil {
		t = &fanoutTopic{name: name}
		r.topics[name] = t
	}
	return t
}

func messageResult(m Message) Result {
	return Result{Code: "ok", Message: &m} // Return a copy, never a ring slot.
}

func (r *fanoutRouter) publish(c Command) Result {
	t := r.topic(c.Topic)
	t.head++
	m := Message{Seq: t.head, Payload: c.Payload}
	if t.retained.size == r.retention {
		t.retained.pop()
	}
	t.retained.push(m, r.retention)
	oldest := t.oldestRetained()

	for s := range t.subscribers {
		switch s.mode {
		case needsResync:
			continue
		case catchingUp:
			// Replay uses shared history, so only expiry needs a publish-time update.
			if s.cursor+1 < oldest {
				s.mode = needsResync
				s.gap = true
			}
			continue
		}
		if s.queue.size == s.capacity {
			s.dropped++
			s.gap = true
			if s.policy == "drop_newest" {
				continue
			}
			s.queue.pop()
		}
		s.queue.push(m, s.capacity)
	}
	return messageResult(m)
}

func (r *fanoutRouter) subscribe(c Command) Result {
	if r.byID[c.ID] != nil {
		return Result{Code: "exists"}
	}
	t := r.topic(c.Topic)
	s := &fanoutSubscriber{topic: t, capacity: c.Capacity, policy: c.Policy, cursor: t.head}
	if t.subscribers == nil {
		t.subscribers = make(map[*fanoutSubscriber]struct{})
	}
	t.subscribers[s] = struct{}{}
	r.byID[c.ID] = s
	return Result{Code: "ok"}
}

func (r *fanoutRouter) unsubscribe(id string) Result {
	s := r.byID[id]
	if s == nil {
		return Result{Code: "missing"}
	}
	// Removing both indexes lets the subscriber and its queued payloads be reclaimed.
	delete(r.byID, id)
	t := s.topic
	delete(t.subscribers, s)
	if len(t.subscribers) == 0 {
		t.subscribers = nil
		if t.head == 0 {
			delete(r.topics, t.name)
		}
	}
	return Result{Code: "ok"}
}

func (r *fanoutRouter) inspect(id string) Result {
	if id == "" {
		return Result{Code: "ok", Subscribers: len(r.byID)}
	}
	s := r.byID[id]
	if s == nil {
		return Result{Code: "missing"}
	}
	return Result{Code: "ok", Status: &Status{
		Cursor: s.cursor, Pending: s.queue.size, Dropped: s.dropped, Gap: s.gap,
	}}
}

func (r *fanoutRouter) poll(id string) Result {
	s := r.byID[id]
	if s == nil {
		return Result{Code: "missing"}
	}
	var m Message
	switch s.mode {
	case needsResync:
		return Result{Code: "resync_required"}
	case catchingUp:
		// Translate the sequence to a logical offset; at handles physical wrap.
		m = s.topic.retained.at(int(s.cursor + 1 - s.topic.oldestRetained()))
	case live:
		if s.queue.size == 0 {
			if r.closed {
				return Result{Code: "closed"}
			}
			return Result{Code: "empty"}
		}
		m = s.queue.pop()
		if r.closed && s.queue.size == 0 {
			s.queue = messageRing{}
		}
	}
	s.cursor = m.Seq
	if s.mode == catchingUp && s.cursor == s.topic.head {
		s.mode = live
	}
	return messageResult(m)
}

func (r *fanoutRouter) replay(id string, afterSeq uint64) Result {
	s := r.byID[id]
	if s == nil {
		return Result{Code: "missing"}
	}
	cursor := max(afterSeq, s.cursor)
	t := s.topic
	if cursor > t.head {
		return Result{Code: "invalid_cursor"}
	}
	if cursor < t.head && cursor+1 < t.oldestRetained() {
		return Result{Code: "resync_required"}
	}

	// Validate first so a rejected replay leaves the live queue and cursor intact.
	s.queue = messageRing{}
	s.gap = false
	s.cursor = cursor
	s.mode = live
	if cursor < t.head {
		s.mode = catchingUp
	}
	return Result{Code: "ok"}
}
