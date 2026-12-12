package main

import "sync"

// The prototype can assign and time out leases. Its membership and
// rebalance bookkeeping is not yet a safe handoff mechanism.
type leasePrototype struct {
	mu         sync.Mutex
	now        int64
	ttl        int64
	members    map[string]uint64
	partitions map[string]PartitionView
}

func NewArbiter(cfg Config) Arbiter {
	p := &leasePrototype{
		ttl: cfg.TTL, members: make(map[string]uint64),
		partitions: make(map[string]PartitionView, len(cfg.Partitions)),
	}
	for _, partition := range cfg.Partitions {
		p.partitions[partition] = PartitionView{}
	}
	return p
}

func (p *leasePrototype) Apply(e Event) Reply {
	p.mu.Lock()
	defer p.mu.Unlock()

	switch e.Op {
	case "inspect":
		return Reply{Snapshot: p.inspect()}
	case "clock":
		if e.At > p.now {
			p.now = e.At
			for id, slot := range p.partitions {
				if slot.Owner != "" && p.now >= slot.ExpiresAt {
					p.partitions[id] = PartitionView{Epoch: slot.Epoch}
				}
			}
		}
		return Reply{Accepted: true}
	case "join":
		if current := p.members[e.Node]; e.Session > 0 && e.Session >= current {
			p.members[e.Node] = e.Session
			return Reply{Accepted: true}
		}
		return Reply{}
	}

	if e.Session == 0 || p.members[e.Node] != e.Session {
		return Reply{}
	}
	if e.Op == "leave" {
		delete(p.members, e.Node)
		return Reply{Accepted: true}
	}

	slot, known := p.partitions[e.Partition]
	if !known {
		return Reply{}
	}
	if e.Op == "claim" && slot.Owner == "" {
		slot.Owner, slot.OwnerSession = e.Node, e.Session
		slot.Epoch++
		slot.ExpiresAt = p.now + p.ttl
		p.partitions[e.Partition] = slot
		return Reply{Accepted: true, Lease: &Lease{Epoch: slot.Epoch, ExpiresAt: slot.ExpiresAt}}
	}
	if slot.Owner != e.Node || slot.OwnerSession != e.Session || slot.Epoch != e.Epoch {
		return Reply{}
	}

	switch e.Op {
	case "validate_write":
		return Reply{Accepted: true}
	case "renew":
		slot.ExpiresAt = p.now + p.ttl
	case "rebalance":
		if slot.Revoking || e.Target == e.Node || e.TargetSession == 0 || p.members[e.Target] != e.TargetSession {
			return Reply{}
		}
		slot.Revoking, slot.Target, slot.TargetSession = true, e.Target, e.TargetSession
	case "revoke_ack":
		if !slot.Revoking {
			return Reply{}
		}
		slot = PartitionView{Epoch: slot.Epoch}
	default:
		return Reply{}
	}
	p.partitions[e.Partition] = slot
	return Reply{Accepted: true}
}

func (p *leasePrototype) inspect() *Snapshot {
	view := &Snapshot{
		Now: p.now, Members: make(map[string]MemberView, len(p.members)),
		Partitions: make(map[string]PartitionView, len(p.partitions)),
	}
	for node, session := range p.members {
		view.Members[node] = MemberView{Session: session}
	}
	for id, slot := range p.partitions {
		view.Partitions[id] = slot
		if member, ok := view.Members[slot.Owner]; ok {
			member.Load++
			view.Members[slot.Owner] = member
		}
	}
	return view
}
