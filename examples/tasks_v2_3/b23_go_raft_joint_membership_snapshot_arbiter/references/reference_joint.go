package main

import (
	"encoding/json"
	"sort"
)

// Raft with C_old,new and C_new entries. Reads are ordinary log entries:
// their position is established by replication, not by a clock/leader lease.
// Clients can try a different node after a refusal; this implementation does
// not forward them, and only the proposing leader can return their results.
const (
	jointRetry       int64  = 65
	jointElectMin    int64  = 225
	jointElectJitter uint64 = 275
	jointQuorumAge   int64  = 475
	jointStageAge    int64  = 2700
	jointCompact     uint64 = 8
	jointBatch       uint64 = 32
)

type jointRoster struct {
	Old []string `json:"old"`
	New []string `json:"new,omitempty"` // nil in a stable configuration
}

func jointMembers(ids []string) []string {
	out := append([]string(nil), ids...)
	sort.Strings(out)
	j := 0
	for _, id := range out {
		if id != "" && (j == 0 || id != out[j-1]) {
			out[j] = id
			j++
		}
	}
	return out[:j]
}

func jointHas(ids []string, id string) bool {
	i := sort.SearchStrings(ids, id)
	return i < len(ids) && ids[i] == id
}

func jointEqual(a, b []string) bool {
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

func (r jointRoster) includes(id string) bool {
	return jointHas(r.Old, id) || jointHas(r.New, id)
}

func (r jointRoster) all() []string {
	return jointMembers(append(append([]string(nil), r.Old...), r.New...))
}

func jointMajority(ids []string, has func(string) bool) bool {
	count := 0
	for _, id := range ids {
		if has(id) {
			count++
		}
	}
	return count > len(ids)/2
}

func (r jointRoster) quorum(has func(string) bool) bool {
	return jointMajority(r.Old, has) && (len(r.New) == 0 || jointMajority(r.New, has))
}

type jointEntry struct {
	Term   uint64       `json:"term"`
	Kind   string       `json:"kind"` // noop, read, write, joint, stable
	Key    string       `json:"key,omitempty"`
	Value  string       `json:"value,omitempty"`
	Roster *jointRoster `json:"roster,omitempty"`
}

type jointImage struct {
	Index  uint64            `json:"index"`
	Term   uint64            `json:"term"`
	Roster jointRoster       `json:"roster"`
	Values map[string]string `json:"values"`
}

type jointDisk struct {
	Term   uint64       `json:"term"`
	Vote   string       `json:"vote,omitempty"`
	Commit uint64       `json:"commit"`
	Base   jointImage   `json:"snapshot"`
	Log    []jointEntry `json:"tail,omitempty"` // begins at Base.Index+1
}

type jointWire struct {
	Kind    string       `json:"kind"`
	Term    uint64       `json:"term"`
	Seq     uint64       `json:"seq,omitempty"`
	Round   uint64       `json:"round,omitempty"`
	Index   uint64       `json:"index,omitempty"` // last log index (vote), prev index (append)
	LogTerm uint64       `json:"log_term,omitempty"`
	Commit  uint64       `json:"commit,omitempty"`
	Entries []jointEntry `json:"entries,omitempty"`
	Image   *jointImage  `json:"image,omitempty"`
	OK      bool         `json:"ok,omitempty"`
	Hint    uint64       `json:"hint,omitempty"` // next index to try on rejection
}

type jointFlight struct {
	when     int64
	prev, hi uint64
	snapshot bool
}

type jointPeer struct {
	next, match        uint64
	lastPrev, lastHigh uint64
	lastCommit         uint64
	lastSnapshot       bool
	sent, contacted    bool
	sentAt, contactAt  int64
	flights            map[uint64]jointFlight
}

type jointResize struct {
	id       string
	target   []string
	fence    uint64 // warm up a majority of the target before appending C_old,new
	deadline int64
	logged   bool
}

type jointNode struct {
	id              string
	disk            jointDisk
	values          map[string]string
	applied, active jointRoster
	activeAt        uint64
	dirty           bool
	clockStarted    bool
	now             int64
	role            string
	deadline        int64
	contactUntil    int64
	heardLeader     bool
	leaderSeq       uint64
	entropy         uint64
	campaign        uint64
	probing         bool
	electionSentAt  int64
	votes           map[string]bool
	leadGrace       int64
	seq             uint64
	peers           map[string]*jointPeer
	retiring        map[string]int64
	waiting         map[uint64]string // clients local to this leader, by log position
	pending         map[string]bool
	resize          *jointResize
	packets         []Packet
	results         []Result
}

func jointCopy(values map[string]string) map[string]string {
	out := make(map[string]string, len(values))
	for k, v := range values {
		out[k] = v
	}
	return out
}

func NewNode(config Config, disk []byte) Node {
	n := &jointNode{id: config.ID, role: "follower"}
	for i := 0; i < len(n.id); i++ {
		n.entropy = n.entropy*131 + uint64(n.id[i])
	}
	if len(disk) == 0 {
		n.disk.Base = jointImage{Roster: jointRoster{Old: jointMembers(config.Initial)}, Values: map[string]string{}}
		n.dirty = true
	} else if err := json.Unmarshal(disk, &n.disk); err != nil {
		// The host only restores an exact durable image, never torn writes.
		panic(err)
	}
	n.values = jointCopy(n.disk.Base.Values)
	n.applied = n.disk.Base.Roster
	for i := n.disk.Base.Index + 1; i <= n.disk.Commit; i++ {
		n.applyEntry(i, n.entry(i))
	}
	n.refreshRoster()
	return n
}

func (n *jointNode) last() uint64 { return n.disk.Base.Index + uint64(len(n.disk.Log)) }

func (n *jointNode) entry(i uint64) jointEntry {
	return n.disk.Log[i-n.disk.Base.Index-1]
}

func (n *jointNode) termAt(i uint64) (uint64, bool) {
	if i == n.disk.Base.Index {
		return n.disk.Base.Term, true
	}
	if i < n.disk.Base.Index || i > n.last() {
		return 0, false
	}
	return n.entry(i).Term, true
}

func (n *jointNode) lastTerm() uint64 {
	t, _ := n.termAt(n.last())
	return t
}

func (n *jointNode) refreshRoster() {
	// Election/replication quorums use the latest configuration in the log,
	// including an uncommitted one, not the state machine's applied roster.
	for i := n.last(); i > n.disk.Base.Index; i-- {
		if r := n.entry(i).Roster; r != nil {
			n.active, n.activeAt = *r, i
			return
		}
	}
	n.active, n.activeAt = n.disk.Base.Roster, n.disk.Base.Index
}

func (n *jointNode) append(e jointEntry) uint64 {
	e.Term = n.disk.Term
	n.disk.Log = append(n.disk.Log, e)
	n.dirty = true
	if e.Roster != nil {
		n.active, n.activeAt = *e.Roster, n.last()
	}
	return n.last()
}

func (n *jointNode) resetElection() {
	// A per-host, per-attempt deterministic jitter (SplitMix64 finalizer).
	n.entropy += 0x9e3779b97f4a7c15 + n.disk.Term
	x := n.entropy
	x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9
	x = (x ^ (x >> 27)) * 0x94d049bb133111eb
	x ^= x >> 31
	n.deadline = n.now + jointElectMin + int64(x%jointElectJitter)
}

func (n *jointNode) send(to string, msg jointWire) {
	msg.Term = n.disk.Term
	body, err := json.Marshal(msg)
	if err != nil {
		panic(err)
	}
	n.packets = append(n.packets, Packet{From: n.id, To: to, Data: body})
}

func (n *jointNode) result(r Result) {
	delete(n.pending, r.ID)
	n.results = append(n.results, r)
}

func (n *jointNode) becomeFollower(term uint64) {
	if n.role == "leader" {
		// Refusal makes no claim about whether this log entry will eventually
		// commit. The old invocation is never completed at another node.
		ids := make([]string, 0, len(n.pending))
		for id := range n.pending {
			ids = append(ids, id)
		}
		sort.Strings(ids)
		for _, id := range ids {
			n.result(Result{ID: id})
		}
	}
	if term > n.disk.Term {
		n.disk.Term, n.disk.Vote, n.dirty = term, "", true
		n.heardLeader, n.leaderSeq = false, 0
	}
	n.role, n.probing, n.votes = "follower", false, nil
	n.waiting, n.pending, n.resize = nil, nil, nil
	n.peers, n.retiring = nil, nil
	n.resetElection()
}

func (n *jointNode) startProbe() {
	n.resetElection()
	n.role = "follower"
	n.probing = true
	n.campaign = uint64(n.now)
	n.votes = map[string]bool{n.id: true}
	if n.active.quorum(func(id string) bool { return n.votes[id] }) {
		n.startVote()
		return
	}
	n.sendElection()
}

func (n *jointNode) startVote() {
	n.disk.Term++
	n.disk.Vote, n.dirty = n.id, true
	n.heardLeader, n.leaderSeq = false, 0
	n.role, n.probing = "candidate", false
	n.votes = map[string]bool{n.id: true}
	n.resetElection()
	if n.active.quorum(func(id string) bool { return n.votes[id] }) {
		n.becomeLeader()
		return
	}
	n.sendElection()
}

func (n *jointNode) sendElection() {
	m := jointWire{Kind: "vote", Index: n.last(), LogTerm: n.lastTerm()}
	if n.probing {
		m.Kind, m.Seq, m.Round = "probe", n.campaign, n.disk.Term+1
	}
	for _, id := range n.active.all() {
		if !n.votes[id] {
			n.send(id, m)
		}
	}
	n.electionSentAt = n.now
}

func (n *jointNode) upToDate(m jointWire) bool {
	t := n.lastTerm()
	return m.LogTerm > t || (m.LogTerm == t && m.Index >= n.last())
}

func (n *jointNode) becomeLeader() {
	n.role = "leader"
	n.peers = make(map[string]*jointPeer)
	n.retiring = make(map[string]int64)
	n.waiting = make(map[uint64]string)
	n.pending = make(map[string]bool)
	n.leadGrace = n.now + jointQuorumAge
	n.seq = 0
	// Establish a current-term entry so an inherited prefix can commit even
	// when no client is submitting requests.
	n.append(jointEntry{Kind: "noop"})
}

func (n *jointNode) observeLeader(seq uint64) {
	if n.role != "follower" {
		n.becomeFollower(n.disk.Term)
	}
	// Process the replication itself even if reordered. Exact replays and
	// older sends must not keep extending the election timer or pre-vote guard.
	if !n.heardLeader || seq > n.leaderSeq {
		n.heardLeader, n.leaderSeq = true, seq
		n.probing, n.votes = false, nil
		n.contactUntil = n.now + jointElectMin
		n.resetElection()
	}
}

func (n *jointNode) receive(packet Packet) {
	if packet.To != n.id || packet.From == n.id || packet.From == "" {
		return
	}
	from := packet.From
	var m jointWire
	if json.Unmarshal(packet.Data, &m) != nil {
		return
	}
	if m.Kind == "probe" {
		// A probe is not evidence of an election, and cannot advance our term.
		ok := n.role != "leader" && n.now >= n.contactUntil && m.Round > n.disk.Term && n.upToDate(m)
		n.send(from, jointWire{Kind: "probe-reply", OK: ok, Round: m.Round, Seq: m.Seq})
		return
	}
	// Responses only act on the live request which elicited them. Besides
	// avoiding replay across elections this keeps a retired, higher-term
	// host from deposing a leader through a reply to a retirement notice.
	switch m.Kind {
	case "probe-reply":
		if !n.probing || m.Seq != n.campaign || m.Round != n.disk.Term+1 || !n.active.includes(from) {
			return
		}
		if m.Term > n.disk.Term {
			n.becomeFollower(m.Term)
		} else if m.OK {
			n.votes[from] = true
			if n.active.quorum(func(id string) bool { return n.votes[id] }) {
				n.startVote()
			}
		}
		return
	case "vote-reply":
		if n.role != "candidate" || m.Round != n.disk.Term || !n.active.includes(from) {
			return
		}
	case "replica-reply":
		p := n.peers[from]
		if n.role != "leader" || m.Round != n.disk.Term || p == nil {
			return
		}
		flight, live := p.flights[m.Seq]
		if !live || n.now-flight.when >= jointQuorumAge {
			return
		}
		joining := n.resize != nil && !n.resize.logged && jointHas(n.resize.target, from)
		if m.Term > n.disk.Term && !n.active.includes(from) && !joining {
			return
		}
	case "vote":
		if !n.active.includes(from) && !n.upToDate(m) {
			// A stale removed voter cannot increase our term. A candidate
			// from a newer, not-yet-known configuration can still campaign.
			return
		}
	}
	if m.Term > n.disk.Term {
		n.becomeFollower(m.Term)
		n.contactUntil = n.now
	}
	if m.Term < n.disk.Term {
		switch m.Kind {
		case "vote":
			n.send(from, jointWire{Kind: "vote-reply", Round: m.Term})
		case "append", "snapshot":
			n.send(from, jointWire{Kind: "replica-reply", Round: m.Term, Seq: m.Seq})
		}
		return
	}
	switch m.Kind {
	case "vote":
		// A recipient need not yet know the candidate's configuration. It
		// votes based on the durable term, prior vote and log freshness; the
		// candidate counts only voters of *its* latest configuration.
		ok := (n.disk.Vote == "" || n.disk.Vote == from) && n.upToDate(m)
		if ok && n.disk.Vote == "" {
			n.disk.Vote, n.dirty = from, true
			n.probing, n.votes = false, nil
			n.resetElection()
		}
		n.send(from, jointWire{Kind: "vote-reply", Round: m.Term, OK: ok})
	case "vote-reply":
		if n.role == "candidate" && m.OK {
			n.votes[from] = true
			if n.active.quorum(func(id string) bool { return n.votes[id] }) {
				n.becomeLeader()
			}
		}
	case "append":
		n.observeLeader(m.Seq)
		n.followAppend(from, m)
	case "snapshot":
		n.observeLeader(m.Seq)
		n.followSnapshot(from, m)
	case "replica-reply":
		if n.role == "leader" {
			n.leaderReply(from, m)
		}
	}
}

func (n *jointNode) followAppend(from string, m jointWire) {
	reply := jointWire{Kind: "replica-reply", Round: m.Term, Seq: m.Seq}
	term, exists := n.termAt(m.Index)
	if !exists || term != m.LogTerm {
		switch {
		case m.Index < n.disk.Base.Index:
			reply.Hint = n.disk.Base.Index + 1
		case m.Index > n.last():
			reply.Hint = n.last() + 1
		default:
			reply.Hint = m.Index
			for reply.Hint > n.disk.Base.Index+1 && n.entry(reply.Hint-1).Term == term {
				reply.Hint--
			}
		}
		if reply.Hint == 0 {
			reply.Hint = 1
		}
		n.send(from, reply)
		return
	}
	for j, e := range m.Entries {
		i := m.Index + 1 + uint64(j)
		if t, ok := n.termAt(i); ok && t == e.Term {
			continue
		}
		if i <= n.disk.Commit {
			// Never overwrite an applied entry, even on the rejection path.
			reply.Hint = n.disk.Commit + 1
			n.send(from, reply)
			return
		}
		n.disk.Log = append(n.disk.Log[:i-n.disk.Base.Index-1], m.Entries[j:]...)
		n.dirty = true
		n.refreshRoster()
		break
	}
	hi := m.Index + uint64(len(m.Entries))
	// Only the prefix proven to match by THIS request can be committed.
	// A preexisting suffix after hi could be a different leader's log.
	n.commit(min(m.Commit, hi))
	reply.OK = true
	n.send(from, reply)
}

func (n *jointNode) followSnapshot(from string, m jointWire) {
	if m.Image == nil {
		return
	}
	image := *m.Image
	if image.Index > n.disk.Commit {
		// Keep the tail only if the snapshot boundary matches our log. Do not
		// replace newer applied state with a stale or repeated snapshot.
		if t, ok := n.termAt(image.Index); ok && t == image.Term {
			n.disk.Log = append([]jointEntry(nil), n.disk.Log[image.Index-n.disk.Base.Index:]...)
		} else {
			n.disk.Log = nil
		}
		n.disk.Base, n.disk.Commit = image, image.Index
		n.values, n.applied = jointCopy(image.Values), image.Roster
		n.dirty = true
		n.refreshRoster()
	}
	n.send(from, jointWire{Kind: "replica-reply", Round: m.Term, Seq: m.Seq, OK: true})
}

func (n *jointNode) applyEntry(i uint64, e jointEntry) {
	if e.Kind == "write" {
		n.values[e.Key] = e.Value
	}
	if e.Roster != nil {
		if e.Kind == "stable" && n.role == "leader" {
			for _, id := range n.applied.all() {
				if !e.Roster.includes(id) && id != n.id {
					// Notify recently removed hosts of the final commit, without
					// treating them as part of any quorum.
					n.retiring[id] = n.now + jointQuorumAge
				}
			}
			if n.resize != nil && n.resize.logged && jointEqual(n.resize.target, e.Roster.Old) {
				n.result(Result{ID: n.resize.id, OK: true})
				n.resize = nil
			}
		}
		n.applied = *e.Roster
	}
	if id, ok := n.waiting[i]; ok {
		res := Result{ID: id, OK: true}
		if e.Kind == "read" {
			// Read here, at its position in the committed sequence, not after
			// later entries in the same replication batch have taken effect.
			res.Value, res.Found = n.values[e.Key]
		}
		n.result(res)
		delete(n.waiting, i)
	}
}

func (n *jointNode) commit(through uint64) {
	if through <= n.disk.Commit {
		return
	}
	for i := n.disk.Commit + 1; i <= through; i++ {
		n.applyEntry(i, n.entry(i))
	}
	n.disk.Commit = through
	n.dirty = true
	if through-n.disk.Base.Index >= jointCompact {
		term, _ := n.termAt(through)
		image := jointImage{Index: through, Term: term, Roster: n.applied, Values: jointCopy(n.values)}
		n.disk.Log = append([]jointEntry(nil), n.disk.Log[through-n.disk.Base.Index:]...)
		n.disk.Base = image
		n.refreshRoster()
	}
}

func (n *jointNode) onClient(req Request) {
	if n.role != "leader" || !n.active.includes(n.id) {
		n.result(Result{ID: req.ID})
		return
	}
	if n.pending[req.ID] {
		return
	}
	switch req.Op {
	case "read", "write":
		i := n.append(jointEntry{Kind: req.Op, Key: req.Key, Value: req.Value})
		n.pending[req.ID], n.waiting[i] = true, req.ID
	case "resize":
		target := jointMembers(req.Members)
		if len(target) == 0 || n.resize != nil || len(n.active.New) != 0 || n.activeAt > n.disk.Commit {
			n.result(Result{ID: req.ID})
			return
		}
		n.pending[req.ID] = true
		if jointEqual(target, n.active.Old) {
			n.waiting[n.append(jointEntry{Kind: "noop"})] = req.ID
		} else {
			n.resize = &jointResize{id: req.ID, target: target, fence: n.last(), deadline: n.now + jointStageAge}
		}
	default:
		n.result(Result{ID: req.ID})
	}
}

func (n *jointNode) leaderReply(from string, m jointWire) {
	p := n.peers[from]
	if p == nil {
		return
	}
	f, ok := p.flights[m.Seq]
	if !ok {
		return
	}
	delete(p.flights, m.Seq)
	if n.now-f.when >= jointQuorumAge {
		return
	}
	if !p.contacted || f.when > p.contactAt {
		p.contacted, p.contactAt = true, f.when
	}
	if m.OK {
		// Match comes from the term's outstanding request, not from an
		// advertised follower index, and it never moves backward.
		p.match = max(p.match, f.hi)
		p.next = max(p.next, p.match+1)
	} else if !f.snapshot && f.prev >= p.match && f.prev+1 == p.next && m.Hint != 0 {
		// A delayed failure cannot undo a more advanced successful probe.
		p.next = max(p.match+1, min(m.Hint, n.last()+1))
	}
}

func (n *jointNode) fresh(id string) bool {
	if id == n.id {
		return true
	}
	p := n.peers[id]
	return p != nil && p.contacted && n.now-p.contactAt < jointQuorumAge
}

func (n *jointNode) replicate(id string, p *jointPeer, force bool) {
	prev, hi, commit := p.next-1, n.disk.Base.Index, n.disk.Base.Index
	snapshot := p.next <= n.disk.Base.Index
	if !snapshot {
		hi = min(n.last(), prev+jointBatch)
		commit = min(n.disk.Commit, hi)
	}
	if !force && p.sent && n.now-p.sentAt < jointRetry &&
		p.lastPrev == prev && p.lastCommit == commit && p.lastSnapshot == snapshot &&
		(p.lastHigh == hi || (!snapshot && p.lastHigh > prev && p.lastHigh < hi && n.now == p.sentAt)) {
		return
	}
	for seq, f := range p.flights {
		if n.now-f.when >= jointQuorumAge {
			delete(p.flights, seq)
		}
	}
	n.seq++
	p.flights[n.seq] = jointFlight{when: n.now, prev: prev, hi: hi, snapshot: snapshot}
	p.sent, p.sentAt = true, n.now
	p.lastPrev, p.lastHigh, p.lastCommit, p.lastSnapshot = prev, hi, commit, snapshot
	if snapshot {
		n.send(id, jointWire{Kind: "snapshot", Seq: n.seq, Image: &n.disk.Base})
	} else {
		t, _ := n.termAt(prev)
		entries := n.disk.Log[prev-n.disk.Base.Index : hi-n.disk.Base.Index]
		n.send(id, jointWire{Kind: "append", Seq: n.seq, Index: prev, LogTerm: t, Commit: commit, Entries: entries})
	}
}

func (n *jointNode) broadcast(force bool) {
	ids := append(n.applied.all(), n.active.all()...)
	if n.resize != nil && !n.resize.logged {
		ids = append(ids, n.resize.target...)
	}
	for id, until := range n.retiring {
		if n.now < until {
			ids = append(ids, id)
		} else {
			delete(n.retiring, id)
		}
	}
	ids = jointMembers(ids)
	for id := range n.peers {
		if !jointHas(ids, id) {
			delete(n.peers, id)
		}
	}
	for _, id := range ids {
		if id == n.id {
			continue
		}
		p := n.peers[id]
		if p == nil {
			p = &jointPeer{next: n.last() + 1, flights: make(map[uint64]jointFlight)}
			n.peers[id] = p
		}
		n.replicate(id, p, force)
	}
}

func (n *jointNode) leaderWork() {
	if n.now >= n.leadGrace && !n.active.quorum(n.fresh) {
		n.becomeFollower(n.disk.Term)
		return
	}
	for {
		before := n.disk.Commit
		for i := n.last(); i > n.disk.Commit; i-- {
			if n.entry(i).Term != n.disk.Term {
				break // Raft may not count replicas to commit an older-term entry.
			}
			// Once C_new is appended, its majority is enough for this
			// suffix: the already-committed joint entry excludes an old-
			// only leader, and joint elections still intersect C_new.
			if n.active.quorum(func(id string) bool {
				if id == n.id {
					return true
				}
				p := n.peers[id]
				return p != nil && p.match >= i
			}) {
				n.commit(i)
				break
			}
		}
		if !n.active.includes(n.id) && n.activeAt <= n.disk.Commit {
			// A departing leader can drive C_new to commitment, but may not
			// remain leader afterward. Report the commit promptly to the peers.
			n.broadcast(true)
			n.becomeFollower(n.disk.Term)
			return
		}
		if len(n.active.New) != 0 && n.activeAt <= n.disk.Commit {
			// A final configuration may only be created after committing the
			// joint configuration. An elected successor can do this as well.
			n.append(jointEntry{Kind: "stable", Roster: &jointRoster{Old: n.active.New}})
			continue
		}
		if s := n.resize; s != nil && !s.logged {
			if n.now >= s.deadline {
				n.result(Result{ID: s.id})
				n.resize = nil
			} else if n.disk.Commit >= s.fence && jointMajority(s.target, func(id string) bool {
				p := n.peers[id]
				return id == n.id || (p != nil && p.match >= s.fence && n.fresh(id))
			}) {
				n.append(jointEntry{Kind: "joint", Roster: &jointRoster{Old: n.active.Old, New: s.target}})
				s.logged = true
				n.leadGrace = n.now + jointQuorumAge
				continue
			}
		}
		if n.disk.Commit == before {
			break
		}
	}
	n.broadcast(false)
}

func (n *jointNode) Step(event Event) Effects {
	n.now = event.Now
	n.packets, n.results = nil, nil
	if !n.clockStarted {
		n.clockStarted = true
		n.contactUntil = n.now
		n.resetElection()
	}
	if event.Packet != nil {
		n.receive(*event.Packet)
	}
	if event.Client != nil {
		n.onClient(*event.Client)
	}
	if n.role != "leader" && n.active.includes(n.id) {
		if n.now >= n.deadline {
			n.startProbe()
		} else if (n.probing || n.role == "candidate") && n.now-n.electionSentAt >= jointRetry {
			n.sendElection()
		}
	}
	if n.role == "leader" {
		n.leaderWork()
	}
	effects := Effects{Packets: n.packets, Results: n.results, View: View{Values: jointCopy(n.values), Members: n.applied.all()}}
	if n.dirty {
		var err error
		effects.Disk, err = json.Marshal(n.disk)
		if err != nil {
			panic(err)
		}
		n.dirty = false
	}
	return effects
}
