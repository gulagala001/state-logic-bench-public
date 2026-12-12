package main

import "sync"

type memberIncarnation struct {
	session uint64 // highest session ever accepted for this node
	live    bool
}

type indexedArbiter struct {
	mu         sync.Mutex
	now        int64
	ttl        int64
	members    map[string]memberIncarnation
	index      map[string]int
	partitions []PartitionView
}

func NewArbiter(cfg Config) Arbiter {
	a := &indexedArbiter{
		ttl:        cfg.TTL,
		members:    make(map[string]memberIncarnation),
		index:      make(map[string]int, len(cfg.Partitions)),
		partitions: make([]PartitionView, len(cfg.Partitions)),
	}
	for i, name := range cfg.Partitions {
		a.index[name] = i
	}
	return a
}

func (a *indexedArbiter) Apply(e Event) Reply {
	a.mu.Lock()
	defer a.mu.Unlock()

	switch e.Op {
	case "join":
		return Reply{Accepted: a.join(e.Node, e.Session)}
	case "leave":
		if !a.isLive(e.Node, e.Session) {
			return Reply{}
		}
		a.retire(e.Node, e.Session)
		return Reply{Accepted: true}
	case "clock":
		a.advance(e.At)
		return Reply{Accepted: true}
	case "inspect":
		return Reply{Snapshot: a.snapshot()}
	}

	i, ok := a.index[e.Partition]
	if !ok {
		return Reply{}
	}
	p := &a.partitions[i]
	switch e.Op {
	case "claim":
		if !a.isLive(e.Node, e.Session) || p.Owner != "" {
			return Reply{}
		}
		if p.Target != "" && (p.Target != e.Node || p.TargetSession != e.Session) {
			return Reply{}
		}
		if p.Epoch == ^uint64(0) {
			return Reply{} // Never wrap and accidentally authorize an old writer.
		}
		p.Epoch++
		p.Owner, p.OwnerSession = e.Node, e.Session
		p.ExpiresAt = a.now + a.ttl
		clearTarget(p)
		return Reply{Accepted: true, Lease: &Lease{Epoch: p.Epoch, ExpiresAt: p.ExpiresAt}}
	case "renew", "validate_write", "rebalance":
		// Expiration and retirement remove owners eagerly; only a matching,
		// unfenced incumbent can use the slot here.
		if p.Revoking || !matchesOwner(p, e) {
			return Reply{}
		}
		switch e.Op {
		case "renew":
			p.ExpiresAt = a.now + a.ttl
		case "rebalance":
			if e.Target == e.Node || !a.isLive(e.Target, e.TargetSession) {
				return Reply{}
			}
			p.Revoking = true
			p.Target, p.TargetSession = e.Target, e.TargetSession
		}
	case "revoke_ack":
		if !p.Revoking || !matchesOwner(p, e) {
			return Reply{}
		}
		a.release(p, a.now)
	default:
		return Reply{}
	}
	return Reply{Accepted: true}
}

func matchesOwner(p *PartitionView, e Event) bool {
	return p.Owner != "" && p.Owner == e.Node && p.OwnerSession == e.Session && p.Epoch == e.Epoch
}

func (a *indexedArbiter) isLive(node string, session uint64) bool {
	m := a.members[node]
	return m.live && m.session == session
}

func (a *indexedArbiter) join(node string, session uint64) bool {
	m := a.members[node]
	if session <= m.session {
		return m.live && session == m.session
	}
	if m.live {
		a.retire(node, m.session)
	}
	a.members[node] = memberIncarnation{session: session, live: true}
	return true
}

func (a *indexedArbiter) retire(node string, session uint64) {
	a.members[node] = memberIncarnation{session: session}
	for i := range a.partitions {
		p := &a.partitions[i]
		if p.Target == node && p.TargetSession == session {
			clearTarget(p)
		}
		if p.Owner == node && p.OwnerSession == session {
			a.release(p, a.now)
		}
	}
}

func clearTarget(p *PartitionView) {
	p.Target, p.TargetSession, p.ReservedUntil = "", 0, 0
}

func (a *indexedArbiter) release(p *PartitionView, releasedAt int64) {
	// Preserve the last issued epoch. A target, if present, is live:
	// retire removes all roles for that incarnation in the same transition.
	p.Owner, p.OwnerSession, p.ExpiresAt, p.Revoking = "", 0, 0, false
	if p.Target != "" {
		p.ReservedUntil = releasedAt + a.ttl
	}
}

func (a *indexedArbiter) advance(at int64) {
	if at <= a.now {
		return
	}
	a.now = at
	for i := range a.partitions {
		p := &a.partitions[i]
		if p.Owner != "" && a.now >= p.ExpiresAt {
			// A jump may cross both the lease deadline and the reservation
			// deadline. Start the reservation at expiration, not at arrival.
			a.release(p, p.ExpiresAt)
		}
		if p.ReservedUntil != 0 && a.now >= p.ReservedUntil {
			clearTarget(p)
		}
	}
}

func (a *indexedArbiter) snapshot() *Snapshot {
	s := &Snapshot{
		Now:        a.now,
		Members:    make(map[string]MemberView),
		Partitions: make(map[string]PartitionView, len(a.index)),
	}
	for node, m := range a.members {
		if m.live {
			s.Members[node] = MemberView{Session: m.session}
		}
	}
	for name, i := range a.index {
		p := a.partitions[i]
		s.Partitions[name] = p
		if p.Owner != "" {
			m := s.Members[p.Owner]
			m.Load++
			s.Members[p.Owner] = m
		}
	}
	return s
}
