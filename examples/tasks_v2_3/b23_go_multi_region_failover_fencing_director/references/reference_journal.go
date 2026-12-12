package main

// The director owns an append-only commit journal, not independent image maps.
// A local read is a projection over that region's delivered prefix. Replication
// carries immutable prefix cuts, and handoff uses a bounded cohort sealed at
// the point an operator move starts draining.
type journalEntry struct {
	key, value string
}

type journalRequest struct {
	site   string
	entry  journalEntry
	began  int64
	landed bool
}

type journalReplica struct {
	cut   int
	bad   bool
	badAt int64
}

type handoff struct {
	destination string
	sealed      bool
	expires     int64
}

type journalDirector struct {
	roster       []string
	local        map[string]journalReplica
	log          []journalEntry
	transfers    map[string]int
	pending      map[string]journalRequest
	writer       string
	move         handoff
	lastProgress int64
}

func NewDirector(cfg Config) Director {
	d := &journalDirector{
		roster: append([]string(nil), cfg.Regions...), writer: cfg.Primary,
		local: map[string]journalReplica{}, transfers: map[string]int{}, pending: map[string]journalRequest{},
	}
	for _, id := range d.roster {
		d.local[id] = journalReplica{}
	}
	return d
}

func (d *journalDirector) switchTo(id string, now int64) {
	// Drop the whole old mailbox. Fresh invocation IDs prevent old deliveries
	// from matching new admissions, even after returning to the same region.
	clear(d.pending)
	d.writer, d.move, d.lastProgress = id, handoff{}, now
}

func (d *journalDirector) eligible(id string) bool {
	r := d.local[id]
	return !r.bad && r.cut == len(d.log)
}

func (d *journalDirector) choose(now int64) {
	p := d.local[d.writer]
	failure := p.bad && now-p.badAt >= 680 && now-d.lastProgress >= 680
	if !failure && now-d.lastProgress >= 940 {
		for _, req := range d.pending {
			if now-req.began >= 940 {
				failure = true
				break
			}
		}
	}
	if failure {
		// Prefer a safe destination already requested by the operator.
		if id := d.move.destination; id != "" && d.eligible(id) {
			d.switchTo(id, now)
			return
		}
		for i := len(d.roster) - 1; i >= 0; i-- {
			if id := d.roster[i]; id != d.writer && d.eligible(id) {
				d.switchTo(id, now)
				return
			}
		}
	}
	if id := d.move.destination; id != "" {
		if d.local[id].bad || (d.move.sealed && now >= d.move.expires) {
			d.move = handoff{}
		} else if d.eligible(id) {
			if len(d.pending) == 0 {
				d.switchTo(id, now)
			} else if !d.move.sealed {
				d.move.sealed, d.move.expires = true, now+750
			}
		}
	}
}

func (d *journalDirector) Step(e Event) Reply {
	out := Reply{}
	r := d.local[e.Region]
	switch e.Kind {
	case "probe":
		if r.bad == e.Healthy {
			r.bad, r.badAt = !e.Healthy, e.Now
			d.local[e.Region] = r
		}
	case "write":
		if e.Region == d.writer && !d.move.sealed {
			d.pending[e.ID] = journalRequest{e.Region, journalEntry{e.Key, e.Value}, e.Now, false}
			out.Accepted = true
		}
	case "arrive":
		if req, ok := d.pending[e.ID]; ok && req.site == e.Region {
			req.landed = true
			d.pending[e.ID] = req
		}
	case "return":
		if req, ok := d.pending[e.ID]; ok && req.landed && req.site == e.Region && e.Region == d.writer {
			delete(d.pending, e.ID)
			d.log = append(d.log, req.entry)
			r.cut = len(d.log)
			d.local[e.Region] = r
			d.lastProgress, out.Committed = e.Now, true
		}
	case "capture":
		d.transfers[e.ID] = r.cut
	case "install":
		if cut := d.transfers[e.ID]; cut > r.cut {
			r.cut = cut
			d.local[e.Region] = r
		}
	case "read":
		out.Read = &Reading{Current: r.cut == len(d.log)}
		for i := r.cut - 1; i >= 0; i-- {
			if entry := d.log[i]; entry.key == e.Key {
				out.Read.Found, out.Read.Value = true, entry.value
				break
			}
		}
	case "move":
		if e.Region == d.writer {
			d.move = handoff{}
		} else if d.move.destination != e.Region {
			d.move = handoff{destination: e.Region}
		}
	}
	d.choose(e.Now)
	out.Primary = d.writer
	return out
}
