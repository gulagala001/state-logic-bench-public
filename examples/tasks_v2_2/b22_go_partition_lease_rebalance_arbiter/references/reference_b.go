package main

import "sync"

// An incarnation is never reused. Keeping its retirement time lets untouched
// partitions resolve a departure versus a TTL expiry in chronological order.
type leaseIncarnation struct {
	node      string
	session   uint64
	retired   bool
	retiredAt int64
}

type leaseSlotState struct {
	epoch         uint64
	owner         *leaseIncarnation
	expiresAt     int64
	revoking      bool
	nominee       *leaseIncarnation
	reservedUntil int64
}

func (s leaseSlotState) released(at, ttl int64) leaseSlotState {
	vacant := leaseSlotState{epoch: s.epoch}
	if s.nominee != nil && !s.nominee.retired {
		vacant.nominee = s.nominee
		vacant.reservedUntil = at + ttl
	}
	return vacant
}

// current is a projection, not a write. Even a never-revisited slot needs
// only the present clock and the retirement facts of its own two roles.
func (s leaseSlotState) current(now, ttl int64) leaseSlotState {
	if s.owner != nil {
		releaseAt := s.expiresAt
		if s.owner.retired && s.owner.retiredAt < releaseAt {
			releaseAt = s.owner.retiredAt
		}
		if now >= releaseAt {
			s = s.released(releaseAt, ttl)
		}
	}
	if s.nominee != nil && (s.nominee.retired || (s.owner == nil && now >= s.reservedUntil)) {
		s.nominee = nil
		s.reservedUntil = 0
	}
	return s
}

// The fence tokens deliberately start beyond JSON's exact float64 integer
// range. The contract carries them as uint64, and callers must echo them exactly.
func nextLeaseEpoch(previous uint64) (uint64, bool) {
	const first uint64 = 1<<54 + 1
	if previous == 0 {
		return first, true
	}
	if previous > ^uint64(0)-2 {
		return 0, false
	}
	return previous + 2, true
}

type leaseSlot struct {
	mu    sync.Mutex
	state leaseSlotState
}

type leaseDirectory struct {
	// Partition operations take this lock in shared mode before their slot
	// lock. Clock and membership changes take it exclusively but never sweep
	// the slots. Inspect takes it exclusively to read one consistent cut.
	mu     sync.RWMutex
	now    int64
	ttl    int64
	latest map[string]*leaseIncarnation
	slots  map[string]*leaseSlot
}

func NewArbiter(config Config) Arbiter {
	a := &leaseDirectory{
		ttl:    config.TTL,
		latest: make(map[string]*leaseIncarnation),
		slots:  make(map[string]*leaseSlot, len(config.Partitions)),
	}
	for _, partition := range config.Partitions {
		a.slots[partition] = &leaseSlot{}
	}
	return a
}

func (a *leaseDirectory) Apply(e Event) Reply {
	switch e.Op {
	case "clock":
		a.mu.Lock()
		if e.At > a.now {
			a.now = e.At
		}
		a.mu.Unlock()
		return Reply{Accepted: true}
	case "join", "leave":
		return Reply{Accepted: a.changeMembership(e)}
	case "inspect":
		return Reply{Snapshot: a.inspect()}
	case "claim", "validate_write", "renew", "rebalance", "revoke_ack":
		return a.applyToSlot(e)
	default:
		return Reply{}
	}
}

func (a *leaseDirectory) changeMembership(e Event) bool {
	a.mu.Lock()
	defer a.mu.Unlock()

	prior := a.latest[e.Node]
	if e.Op == "leave" {
		if prior == nil || prior.retired || prior.session != e.Session {
			return false
		}
		prior.retired, prior.retiredAt = true, a.now
		return true
	}
	if e.Node == "" || e.Session == 0 {
		return false
	}
	if prior != nil {
		if e.Session < prior.session {
			return false
		}
		if e.Session == prior.session {
			return !prior.retired
		}
		if !prior.retired {
			prior.retired, prior.retiredAt = true, a.now
		}
	}
	a.latest[e.Node] = &leaseIncarnation{node: e.Node, session: e.Session}
	return true
}

// live requires the directory lock (shared is enough).
func (a *leaseDirectory) live(node string, session uint64) *leaseIncarnation {
	member := a.latest[node]
	if member == nil || member.retired || member.session != session {
		return nil
	}
	return member
}

func (a *leaseDirectory) applyToSlot(e Event) Reply {
	a.mu.RLock()
	defer a.mu.RUnlock()

	slot := a.slots[e.Partition]
	member := a.live(e.Node, e.Session)
	if slot == nil || member == nil {
		return Reply{}
	}
	slot.mu.Lock()
	defer slot.mu.Unlock()

	s := slot.state.current(a.now, a.ttl)
	if e.Op == "claim" {
		if s.owner != nil || (s.nominee != nil && s.nominee != member) {
			return Reply{}
		}
		epoch, ok := nextLeaseEpoch(s.epoch)
		if !ok {
			return Reply{}
		}
		expiresAt := a.now + a.ttl
		slot.state = leaseSlotState{epoch: epoch, owner: member, expiresAt: expiresAt}
		return Reply{Accepted: true, Lease: &Lease{Epoch: epoch, ExpiresAt: expiresAt}}
	}
	if s.owner != member || s.epoch != e.Epoch {
		return Reply{}
	}
	if e.Op == "revoke_ack" {
		if !s.revoking {
			return Reply{}
		}
		slot.state = s.released(a.now, a.ttl)
		return Reply{Accepted: true}
	}
	if s.revoking {
		return Reply{}
	}
	switch e.Op {
	case "renew":
		s.expiresAt = a.now + a.ttl
		slot.state = s
	case "rebalance":
		target := a.live(e.Target, e.TargetSession)
		if target == nil || target == member {
			return Reply{}
		}
		s.revoking, s.nominee = true, target
		slot.state = s
	case "validate_write":
		// The current, unfenced incarnation and epoch matched above.
	}
	return Reply{Accepted: true}
}

func (a *leaseDirectory) inspect() *Snapshot {
	a.mu.Lock()
	defer a.mu.Unlock()

	snapshot := &Snapshot{
		Now:        a.now,
		Members:    make(map[string]MemberView),
		Partitions: make(map[string]PartitionView, len(a.slots)),
	}
	for node, member := range a.latest {
		if !member.retired {
			snapshot.Members[node] = MemberView{Session: member.session}
		}
	}
	for partition, slot := range a.slots {
		s := slot.state.current(a.now, a.ttl)
		view := PartitionView{
			Epoch:         s.epoch,
			ExpiresAt:     s.expiresAt,
			Revoking:      s.revoking,
			ReservedUntil: s.reservedUntil,
		}
		if s.owner != nil {
			view.Owner, view.OwnerSession = s.owner.node, s.owner.session
			member := snapshot.Members[view.Owner]
			member.Load++
			snapshot.Members[view.Owner] = member
		}
		if s.nominee != nil {
			view.Target, view.TargetSession = s.nominee.node, s.nominee.session
		}
		snapshot.Partitions[partition] = view
	}
	return snapshot
}
