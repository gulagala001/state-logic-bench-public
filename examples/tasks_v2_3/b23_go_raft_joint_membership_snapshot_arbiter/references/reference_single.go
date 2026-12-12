package main

import (
	"encoding/json"
	"sort"
)

// Single-server Raft. A resize is a replicated workflow, not a volatile
// property of a leader. Each step first commits its *choice* under the existing
// membership, then changes one voter. All leaders extending that prefix must
// therefore introduce the very same successor, even if the first attempt at
// introducing it was never committed. Adjacent majorities intersect; freely
// choosing between two different uncommitted successors would not have that
// property. Elections and replication use the last configuration in the log.
//
// Reads are commands in the log. In particular, a heartbeat, a recent vote,
// and a leader's own applied view do not individually authorize a read.
const (
	srRetry     int64 = 60
	srQuorumAge int64 = 475
	srClientAge int64 = 3500
	srCompact         = 10
	srBatch           = 24
	srBacklog         = 256
)

type srEntry struct {
	Term   int
	Kind   string
	Key    string   `json:",omitempty"`
	Value  string   `json:",omitempty"`
	Voters []string `json:",omitempty"`
}

type srPlan struct {
	Start  int
	Target []string
	Next   []string `json:",omitempty"`
}

// State is the materialized FSM, including the administrative workflow.
// Known is just the set of host IDs to which replication can be attempted;
// knowing a host (learner, current or former voter) gives it no quorum weight.
type srState struct {
	Values   map[string]string
	Voters   []string
	VotersAt int
	Known    []string
	Plan     *srPlan
}

type srSnapshot struct {
	Index int
	Term  int
	State srState
}

type srDisk struct {
	Term   int
	Vote   string
	Commit int
	Base   srSnapshot
	Tail   []srEntry
}

type srWire struct {
	Kind     string
	Term     int
	ConfigAt int         `json:",omitempty"`
	Ballot   int         `json:",omitempty"`
	Round    int64       `json:",omitempty"`
	Granted  bool        `json:",omitempty"`
	Serial   uint64      `json:",omitempty"`
	Sent     int64       `json:",omitempty"`
	Prev     int         `json:",omitempty"`
	PrevTerm int         `json:",omitempty"`
	Commit   int         `json:",omitempty"`
	Entries  []srEntry   `json:",omitempty"`
	Image    *srSnapshot `json:",omitempty"`
	Matched  int         `json:",omitempty"`
	Hint     int         `json:",omitempty"`
	Success  bool        `json:",omitempty"`
}

type srPeer struct {
	next, match    int
	sent, answered uint64
	contact, retry int64
	sentAt         int64
	sentLast       int
	sentCommit     int
}

type srCall struct {
	id       string
	term     int
	deadline int64
	plan     int // set only after this call's own resize entry has applied
}

type srNode struct {
	id   string
	disk srDisk
	fsm  srState
	// The applied cursor is separate from both the compacted boundary and
	// the last log index. latest includes an uncommitted configuration.
	applied, latestAt int
	latest            []string

	now, deadline, leaderUntil, leaderSince int64
	started, dirty                          bool
	role                                    string
	attempt                                 uint64
	probeAt                                 int64
	heard                                   uint64
	ballots                                 map[string]bool
	peers                                   map[string]*srPeer
	calls                                   map[int]srCall
	effects                                 Effects
}

func srSet(ids []string) []string {
	out := append([]string(nil), ids...)
	sort.Strings(out)
	j := 0
	for _, id := range out {
		if id != "" && (j == 0 || out[j-1] != id) {
			out[j] = id
			j++
		}
	}
	return out[:j]
}

func srUnion(a, b []string) []string {
	return srSet(append(append([]string(nil), a...), b...))
}

func srHas(ids []string, id string) bool {
	i := sort.SearchStrings(ids, id)
	return i < len(ids) && ids[i] == id
}

func srSame(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func srQuorum(ids []string, has func(string) bool) bool {
	count := 0
	for _, id := range ids {
		if has(id) {
			count++
		}
	}
	return count > len(ids)/2
}

func srCopyState(s srState) srState {
	t := s
	t.Values = make(map[string]string, len(s.Values))
	for k, v := range s.Values {
		t.Values[k] = v
	}
	// Membership slices are immutable once created. Plan's Next field is
	// replaced, not edited in place, so only the Plan record needs copying.
	if s.Plan != nil {
		p := *s.Plan
		t.Plan = &p
	}
	return t
}

func NewNode(c Config, data []byte) Node {
	n := &srNode{id: c.ID, calls: make(map[int]srCall)}
	founders := srSet(c.Initial)
	n.disk.Base.State = srState{Values: make(map[string]string), Voters: founders, Known: founders}
	if len(data) > 0 {
		if err := json.Unmarshal(data, &n.disk); err != nil {
			panic(err) // the host supplies an atomic image emitted by this node
		}
	}
	n.fsm = srCopyState(n.disk.Base.State)
	n.applied = n.disk.Base.Index
	n.refreshVoters()
	n.apply()
	return n
}

func (n *srNode) last() int { return n.disk.Base.Index + len(n.disk.Tail) }

func (n *srNode) logTerm(i int) int {
	if i == n.disk.Base.Index {
		return n.disk.Base.Term
	}
	if i < n.disk.Base.Index || i > n.last() {
		return -1
	}
	return n.disk.Tail[i-n.disk.Base.Index-1].Term
}

func (n *srNode) refreshVoters() {
	n.latest, n.latestAt = n.disk.Base.State.Voters, n.disk.Base.State.VotersAt
	for i := len(n.disk.Tail) - 1; i >= 0; i-- {
		if e := n.disk.Tail[i]; e.Kind == "voters" {
			n.latest, n.latestAt = e.Voters, n.disk.Base.Index+i+1
			break
		}
	}
}

func (n *srNode) append(e srEntry) int {
	e.Term = n.disk.Term
	n.disk.Tail = append(n.disk.Tail, e)
	i := n.last()
	if e.Kind == "voters" {
		n.latest, n.latestAt = e.Voters, i
	}
	n.dirty = true
	return i
}

func (n *srNode) Step(e Event) Effects {
	n.now = e.Now
	n.effects = Effects{}
	if !n.started {
		n.started = true
		n.resetDeadline()
	}
	if p := e.Packet; p != nil && p.To == n.id && p.From != "" && p.From != n.id {
		var w srWire
		if json.Unmarshal(p.Data, &w) == nil {
			n.receive(p.From, w)
		}
	}
	n.onClock()
	if e.Client != nil {
		n.client(*e.Client)
	}
	if n.role == "lead" {
		// At most one topology proposal per event; a singleton can commit
		// these proposals without waiting for network responses.
		n.advanceCommit()
		n.drivePlan()
		n.advanceCommit()
		retire := !srHas(n.latest, n.id) && n.disk.Commit >= n.latestAt
		n.replicate(retire)
		if retire {
			n.follower(n.disk.Term)
		}
	}
	for _, i := range n.callIndices() {
		c := n.calls[i]
		if n.now >= c.deadline {
			n.finish(i, Result{})
		}
	}
	if n.dirty {
		// The host installs this image before sending an acknowledgement,
		// granting a vote, or releasing a client completion.
		n.effects.Disk, _ = json.Marshal(n.disk)
		n.dirty = false
	}
	values := make(map[string]string, len(n.fsm.Values))
	for k, v := range n.fsm.Values {
		values[k] = v
	}
	n.effects.View = View{Values: values, Members: append([]string(nil), n.fsm.Voters...)}
	return n.effects
}

func (n *srNode) send(to string, w srWire) {
	b, _ := json.Marshal(w)
	n.effects.Packets = append(n.effects.Packets, Packet{From: n.id, To: to, Data: b})
}

func (n *srNode) resetDeadline() {
	// A deterministic per-node/per-attempt offset avoids lockstep retries
	// without reading the host clock or a shared randomness source.
	h := uint64(14695981039346656037)
	for i := 0; i < len(n.id); i++ {
		h = (h ^ uint64(n.id[i])) * 1099511628211
	}
	h ^= uint64(n.disk.Term)*0x9e3779b97f4a7c15 ^ n.attempt*0xbf58476d1ce4e5b9
	h = (h ^ (h >> 30)) * 0xbf58476d1ce4e5b9
	h = (h ^ (h >> 27)) * 0x94d049bb133111eb
	n.deadline = n.now + 225 + int64((h^(h>>31))%230)
}

func (n *srNode) follower(term int) {
	if term > n.disk.Term {
		n.disk.Term, n.disk.Vote = term, ""
		n.heard, n.leaderUntil = 0, 0
		n.dirty = true
	}
	n.role, n.ballots, n.peers = "", nil, nil
	n.resetDeadline()
}

func (n *srNode) onClock() {
	if n.role == "lead" {
		if n.now-n.leaderSince >= srQuorumAge && !srQuorum(n.latest, n.recentContact) {
			n.follower(n.disk.Term)
		}
		return
	}
	if n.now < n.deadline || !srHas(n.latest, n.id) {
		return
	}
	n.attempt++
	n.resetDeadline()
	n.role, n.probeAt = "probe", n.now
	n.ballots = map[string]bool{n.id: true}
	if srQuorum(n.latest, n.voted) {
		n.startVote()
		return
	}
	n.pollVoters("probe", n.disk.Term+1)
}

func (n *srNode) voted(id string) bool { return n.ballots[id] }

func (n *srNode) pollVoters(kind string, ballot int) {
	for _, id := range n.latest {
		if id != n.id {
			n.send(id, srWire{
				Kind: kind, Term: n.disk.Term, Ballot: ballot, Round: n.probeAt, ConfigAt: n.latestAt,
				Prev: n.last(), PrevTerm: n.logTerm(n.last()),
			})
		}
	}
}

func (n *srNode) startVote() {
	n.follower(n.disk.Term + 1)
	n.disk.Vote = n.id
	n.role, n.ballots = "vote", map[string]bool{n.id: true}
	if srQuorum(n.latest, n.voted) {
		n.lead()
		return
	}
	n.pollVoters("vote", n.disk.Term)
}

func (n *srNode) lead() {
	n.role, n.leaderSince, n.ballots = "lead", n.now, nil
	n.peers = make(map[string]*srPeer)
	n.append(srEntry{Kind: "barrier"})
}

func (n *srNode) upToDate(w srWire) bool {
	lastTerm := n.logTerm(n.last())
	return w.PrevTerm > lastTerm || (w.PrevTerm == lastTerm && w.Prev >= n.last())
}

func (n *srNode) receive(from string, w srWire) {
	// An isolated old voter may have a large term without being entitled
	// to disrupt the surviving configuration. A newer configuration can
	// still contact a stale/provisioned node; our local membership is not
	// a whitelist for a newer sender. Only actual replies to this node's
	// active term can report a higher term on a replication channel.
	switch w.Kind {
	case "probe", "vote", "append", "install":
		if w.ConfigAt <= n.fsm.VotersAt && !srHas(n.fsm.Voters, from) {
			return
		}
	}
	switch w.Kind {
	case "probe":
		grant := w.Ballot > n.disk.Term && n.now >= n.leaderUntil &&
			n.upToDate(w) && (n.role != "lead" || !srQuorum(n.latest, n.recentContact))
		n.send(from, srWire{Kind: "probeReply", Term: n.disk.Term, Ballot: w.Ballot,
			Round: w.Round, Granted: grant})
		return
	case "probeReply":
		if n.role != "probe" || w.Round != n.probeAt || w.Ballot != n.disk.Term+1 || !srHas(n.latest, from) {
			return
		}
		if w.Term > n.disk.Term {
			n.follower(w.Term)
		} else if w.Granted {
			n.ballots[from] = true
			if srQuorum(n.latest, n.voted) {
				n.startVote()
			}
		}
		return
	case "vote":
		// A term bump, by itself, cannot make a stale log electable.
		if !n.upToDate(w) && w.Term > n.disk.Term {
			n.send(from, srWire{Kind: "voteReply", Term: n.disk.Term, Ballot: w.Term})
			return
		}
	case "voteReply":
		if n.role != "vote" || w.Ballot != n.disk.Term || !srHas(n.latest, from) {
			return
		}
	case "ack":
		p := n.peers[from]
		if n.role != "lead" || w.Ballot != n.disk.Term || p == nil || w.Serial == 0 || w.Serial > p.sent {
			return
		}
		if w.Term > n.disk.Term && !srHas(n.latest, from) &&
			(n.fsm.Plan == nil || !srHas(n.fsm.Plan.Target, from)) {
			return
		}
	case "append", "install":
	default:
		return
	}
	if w.Term > n.disk.Term {
		n.follower(w.Term)
	}
	if w.Term < n.disk.Term {
		switch w.Kind {
		case "vote":
			n.send(from, srWire{Kind: "voteReply", Term: n.disk.Term, Ballot: w.Term})
		case "append", "install":
			n.send(from, srWire{Kind: "ack", Term: n.disk.Term, Ballot: w.Term, Serial: w.Serial, Sent: w.Sent})
		}
		return
	}
	switch w.Kind {
	case "vote":
		grant := (n.disk.Vote == "" || n.disk.Vote == from) && n.upToDate(w)
		if grant && n.disk.Vote == "" {
			n.disk.Vote, n.dirty = from, true
			n.resetDeadline()
		}
		n.send(from, srWire{Kind: "voteReply", Term: n.disk.Term, Ballot: w.Term, Granted: grant})
	case "voteReply":
		if n.role == "vote" && w.Granted && srHas(n.latest, from) {
			n.ballots[from] = true
			if srQuorum(n.latest, n.voted) {
				n.lead()
			}
		}
	case "append", "install":
		if w.Serial > n.heard {
			if n.role != "" {
				n.follower(n.disk.Term)
			}
			n.heard = w.Serial
			if n.now-w.Sent < srQuorumAge {
				n.resetDeadline()
				n.leaderUntil = n.deadline
			}
		}
		if w.Kind == "append" {
			n.receiveAppend(from, w)
		} else {
			n.install(from, w)
		}
	case "ack":
		if n.role == "lead" {
			n.handleAck(from, w)
		}
	}
}

func (n *srNode) advanceCommit() {
	for i := n.last(); i > n.disk.Commit && i >= n.latestAt; i-- {
		// Counting replicas alone cannot commit an entry from an older
		// term. A current-term barrier/command first commits the prefix.
		if n.logTerm(i) != n.disk.Term {
			return
		}
		if srQuorum(n.latest, func(id string) bool {
			if id == n.id {
				return true
			}
			p := n.peers[id]
			return p != nil && p.match >= i
		}) {
			n.commit(i)
			return
		}
	}
}

func (n *srNode) contactSince(id string, age int64) bool {
	if id == n.id {
		return true
	}
	p := n.peers[id]
	return p != nil && p.answered != 0 && n.now-p.contact < age
}

func (n *srNode) recentContact(id string) bool { return n.contactSince(id, srQuorumAge) }

func (n *srNode) replicate(force bool) {
	hosts := srUnion(n.fsm.Known, n.latest)
	for _, id := range hosts {
		if id == n.id {
			continue
		}
		p := n.peers[id]
		if p == nil {
			p = &srPeer{next: n.last(), sentCommit: -1}
			n.peers[id] = p
		}
		newWork := n.last() > p.sentLast && n.now > p.sentAt
		if !force && p.sent > 0 && n.now < p.retry && p.sentCommit == n.disk.Commit && !newWork {
			continue
		}
		p.sent++
		p.retry, p.sentCommit = n.now+srRetry, n.disk.Commit
		p.sentAt, p.sentLast = n.now, n.last()
		w := srWire{Term: n.disk.Term, ConfigAt: n.latestAt, Serial: p.sent, Sent: n.now}
		if p.next <= n.disk.Base.Index {
			w.Kind, w.Image = "install", &n.disk.Base
		} else {
			w.Kind, w.Prev, w.Commit = "append", p.next-1, n.disk.Commit
			w.PrevTerm = n.logTerm(w.Prev)
			lo := w.Prev - n.disk.Base.Index
			hi := lo + srBatch
			if hi > len(n.disk.Tail) {
				hi = len(n.disk.Tail)
			}
			w.Entries = n.disk.Tail[lo:hi]
		}
		n.send(id, w)
	}
}

func (n *srNode) handleAck(from string, w srWire) {
	p := n.peers[from]
	if p == nil || w.Serial > p.sent || w.Serial <= p.answered {
		return
	}
	p.answered, p.contact = w.Serial, w.Sent
	if w.Success {
		if w.Matched > p.match && w.Matched <= n.last() {
			p.match, p.next = w.Matched, w.Matched+1
			if p.next <= n.last() {
				p.retry = n.now
			}
		}
	} else if w.Prev == p.next-1 {
		next := w.Hint
		if next < p.match+1 {
			next = p.match + 1
		}
		if next > n.last()+1 {
			next = n.last() + 1
		}
		if next != p.next {
			p.next, p.retry = next, n.now
		}
	}
}

func (n *srNode) receiveAppend(from string, w srWire) {
	r := srWire{Kind: "ack", Term: n.disk.Term, Ballot: w.Term, Serial: w.Serial, Sent: w.Sent, Prev: w.Prev}
	base := n.disk.Base.Index
	if w.Prev < base {
		r.Hint = base + 1
	} else if w.Prev > n.last() {
		r.Hint = n.last() + 1
	} else if t := n.logTerm(w.Prev); t != w.PrevTerm {
		r.Hint = w.Prev
		for r.Hint > base+1 && n.logTerm(r.Hint-1) == t {
			r.Hint--
		}
	} else {
		for j, e := range w.Entries {
			i := w.Prev + j + 1
			if n.logTerm(i) == e.Term {
				continue
			}
			if i <= n.disk.Commit {
				return // committed prefix is immutable
			}
			n.disk.Tail = append(n.disk.Tail[:i-base-1], w.Entries[j:]...)
			n.refreshVoters()
			n.dirty = true
			break
		}
		r.Success, r.Matched = true, w.Prev+len(w.Entries)
		// A bounded append does not vouch for an unverified local suffix.
		through := w.Commit
		if through > r.Matched {
			through = r.Matched
		}
		n.commit(through)
	}
	n.send(from, r)
}

func (n *srNode) install(from string, w srWire) {
	s := w.Image
	if s == nil {
		return
	}
	if s.Index > n.disk.Commit {
		if n.logTerm(s.Index) == s.Term {
			// The suffix follows the very same prefix and remains usable.
			n.disk.Tail = append([]srEntry(nil), n.disk.Tail[s.Index-n.disk.Base.Index:]...)
		} else {
			n.disk.Tail = nil
		}
		n.disk.Base, n.disk.Commit = *s, s.Index
		n.fsm, n.applied = srCopyState(s.State), s.Index
		n.refreshVoters()
		n.dirty = true
		// A snapshot is a state image, not a historical command response.
		// Keep only calls still verifiable in the suffix or the active plan.
		for _, i := range n.callIndices() {
			c := n.calls[i]
			if i <= s.Index && (c.plan == 0 || s.State.Plan == nil || c.plan != s.State.Plan.Start) {
				n.finish(i, Result{})
			}
		}
	}
	// Delayed snapshots must not replace newer committed state.
	n.send(from, srWire{Kind: "ack", Term: n.disk.Term, Ballot: w.Term, Serial: w.Serial, Sent: w.Sent,
		Success: true, Matched: s.Index})
}

func (n *srNode) commit(i int) {
	if i <= n.disk.Commit {
		return
	}
	n.disk.Commit, n.dirty = i, true
	n.apply()
	if i-n.disk.Base.Index >= srCompact {
		t := n.logTerm(i)
		n.disk.Tail = append([]srEntry(nil), n.disk.Tail[i-n.disk.Base.Index:]...)
		n.disk.Base = srSnapshot{Index: i, Term: t, State: srCopyState(n.fsm)}
		n.refreshVoters()
	}
}

func (n *srNode) client(r Request) {
	if n.role != "lead" || !srHas(n.latest, n.id) || n.last()-n.disk.Commit >= srBacklog {
		n.effects.Results = append(n.effects.Results, Result{ID: r.ID})
		return
	}
	for _, c := range n.calls {
		if c.id == r.ID {
			return
		}
	}
	e := srEntry{Kind: r.Op, Key: r.Key, Value: r.Value}
	switch r.Op {
	case "read":
		// Enqueue a read barrier below; never answer this from the view.
	case "write":
	case "resize":
		e.Voters = srSet(r.Members)
		if len(e.Voters) == 0 {
			n.effects.Results = append(n.effects.Results, Result{ID: r.ID})
			return
		}
	default:
		n.effects.Results = append(n.effects.Results, Result{ID: r.ID})
		return
	}
	i := n.append(e)
	n.calls[i] = srCall{id: r.ID, term: n.disk.Term, deadline: n.now + srClientAge}
}

func (n *srNode) finish(i int, result Result) {
	c, ok := n.calls[i]
	if !ok {
		return
	}
	delete(n.calls, i)
	result.ID = c.id
	n.effects.Results = append(n.effects.Results, result)
}

func (n *srNode) callIndices() []int {
	indices := make([]int, 0, len(n.calls))
	for i := range n.calls {
		indices = append(indices, i)
	}
	sort.Ints(indices)
	return indices
}

func (n *srNode) apply() {
	for n.applied < n.disk.Commit {
		n.applied++
		i := n.applied
		e := n.disk.Tail[i-n.disk.Base.Index-1]
		if c, ok := n.calls[i]; ok && c.term != e.Term {
			n.finish(i, Result{})
		}
		switch e.Kind {
		case "write":
			n.fsm.Values[e.Key] = e.Value
			n.finish(i, Result{OK: true})
		case "read":
			v, ok := n.fsm.Values[e.Key]
			n.finish(i, Result{OK: true, Found: ok, Value: v})
		case "resize":
			if n.fsm.Plan == nil {
				if srSame(n.fsm.Voters, e.Voters) {
					n.finish(i, Result{OK: true})
					break
				}
				n.fsm.Plan = &srPlan{Start: i, Target: e.Voters}
				n.fsm.Known = srUnion(n.fsm.Known, e.Voters)
			}
			if !srSame(n.fsm.Plan.Target, e.Voters) {
				n.finish(i, Result{})
			} else if c, ok := n.calls[i]; ok {
				c.plan = n.fsm.Plan.Start
				n.calls[i] = c
			}
		case "choose":
			n.fsm.Plan.Next = e.Voters
		case "voters":
			n.fsm.Voters, n.fsm.VotersAt = e.Voters, i
			n.fsm.Plan.Next = nil
			if srSame(n.fsm.Voters, n.fsm.Plan.Target) {
				start := n.fsm.Plan.Start
				n.fsm.Plan = nil
				for _, j := range n.callIndices() {
					if n.calls[j].plan == start {
						n.finish(j, Result{OK: true})
					}
				}
			}
		}
	}
}

func (n *srNode) drivePlan() {
	p := n.fsm.Plan
	if p == nil || !srHas(n.latest, n.id) || n.disk.Commit < n.latestAt ||
		n.logTerm(n.disk.Commit) != n.disk.Term {
		return
	}
	if len(p.Next) != 0 {
		n.append(srEntry{Kind: "voters", Voters: p.Next})
		return
	}
	for i := n.disk.Commit + 1; i <= n.last(); i++ {
		if n.disk.Tail[i-n.disk.Base.Index-1].Kind == "choose" {
			return // only one successor choice may be outstanding
		}
	}
	// Prefer adding caught-up learners before shrinking. A failed learner
	// is not required for progress when the remaining peers already form
	// a majority of the proposed set. Similarly try healthy alternatives
	// before removing the incumbent and forcing a leadership handoff.
	var otherAdds [][]string
	for _, id := range p.Target {
		if srHas(n.latest, id) {
			continue
		}
		next := srUnion(n.latest, []string{id})
		if !srQuorum(next, n.recentContact) {
			continue
		}
		peer := n.peers[id]
		if peer != nil && peer.match >= p.Start && n.recentContact(id) {
			n.append(srEntry{Kind: "choose", Voters: next})
			return
		}
		otherAdds = append(otherAdds, next)
	}
	removals := make([]string, 0, len(n.latest))
	for _, id := range n.latest {
		if id != n.id {
			removals = append(removals, id)
		}
	}
	removals = append(removals, n.id)
	for _, id := range removals {
		if srHas(p.Target, id) || len(n.latest) == 1 {
			continue
		}
		if id == n.id && len(otherAdds) != 0 {
			break
		}
		next := make([]string, 0, len(n.latest)-1)
		for _, voter := range n.latest {
			if voter != id {
				next = append(next, voter)
			}
		}
		if srQuorum(next, n.recentContact) {
			n.append(srEntry{Kind: "choose", Voters: next})
			return
		}
	}
	if len(otherAdds) != 0 {
		n.append(srEntry{Kind: "choose", Voters: otherAdds[0]})
	}
}
