package main

import "sync"

// This prototype is a live-only bus. Its queues grow with publisher traffic;
// callers can't detect loss or request recovery yet.
type starterRouter struct {
	mu      sync.Mutex
	closed  bool
	heads   map[string]uint64
	readers map[string]*starterReader
}

type starterReader struct {
	topic   string
	cursor  uint64
	pending []Message
}

func NewRouter(_ Config) Router {
	return &starterRouter{heads: make(map[string]uint64), readers: make(map[string]*starterReader)}
}

func (r *starterRouter) Apply(c Command) Result {
	r.mu.Lock()
	defer r.mu.Unlock()

	if r.closed && (c.Op == "publish" || c.Op == "subscribe" || c.Op == "replay") {
		return Result{Code: "closed"}
	}
	s := r.readers[c.ID]
	switch c.Op {
	case "publish":
		r.heads[c.Topic]++
		m := Message{Seq: r.heads[c.Topic], Payload: c.Payload}
		for _, reader := range r.readers {
			if reader.topic == c.Topic {
				reader.pending = append(reader.pending, m)
			}
		}
		return Result{Code: "ok", Message: &m}
	case "subscribe":
		if s != nil {
			return Result{Code: "exists"}
		}
		r.readers[c.ID] = &starterReader{topic: c.Topic, cursor: r.heads[c.Topic]}
	case "poll":
		if s == nil {
			return Result{Code: "missing"}
		}
		if len(s.pending) == 0 {
			if r.closed {
				return Result{Code: "closed"}
			}
			return Result{Code: "empty"}
		}
		m := s.pending[0]
		s.pending[0] = Message{}
		s.pending = s.pending[1:]
		s.cursor = m.Seq
		return Result{Code: "ok", Message: &m}
	case "inspect":
		if c.ID == "" {
			return Result{Code: "ok", Subscribers: len(r.readers)}
		}
		if s == nil {
			return Result{Code: "missing"}
		}
		return Result{Code: "ok", Status: &Status{Cursor: s.cursor, Pending: len(s.pending)}}
	case "unsubscribe":
		if s == nil {
			return Result{Code: "missing"}
		}
		delete(r.readers, c.ID)
	case "close":
		r.closed = true
	case "replay":
		if s == nil {
			return Result{Code: "missing"}
		}
		return Result{Code: "resync_required"}
	}
	return Result{Code: "ok"}
}
