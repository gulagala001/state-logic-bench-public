package main

// Lease generations fence both transport legs. Regional confirmed images are
// independent, and transfers copy a frozen image rather than a live reference.
type snapshot struct {
	rev uint64
	kv  map[string]string
}

func (s snapshot) copy() snapshot {
	kv := make(map[string]string, len(s.kv))
	for k, v := range s.kv {
		kv[k] = v
	}
	return snapshot{s.rev, kv}
}

type regionState struct {
	image snapshot
	down  bool
	since int64
}

type inFlight struct {
	region, key, value string
	generation         uint64
	admitted           int64
	prepared           bool
}

type snapshotDirector struct {
	order  []string
	sites  map[string]*regionState
	copies map[string]snapshot
	writes map[string]inFlight
	owner  string
	lease  uint64
	head   uint64
	lastOK int64
	target string
	drain  bool
	by     int64
}

func NewDirector(cfg Config) Director {
	d := &snapshotDirector{
		order: append([]string(nil), cfg.Regions...), sites: map[string]*regionState{},
		copies: map[string]snapshot{}, writes: map[string]inFlight{}, owner: cfg.Primary,
		lease: 1,
	}
	for _, id := range cfg.Regions {
		d.sites[id] = &regionState{image: snapshot{kv: map[string]string{}}}
	}
	return d
}

func (d *snapshotDirector) ready(region string) bool {
	s := d.sites[region]
	return s != nil && !s.down && s.image.rev == d.head
}

func (d *snapshotDirector) promote(id string, now int64) {
	d.owner, d.lease, d.lastOK = id, d.lease+1, now
	d.target, d.drain = "", false
	d.writes = map[string]inFlight{}
}

func (d *snapshotDirector) stalled(now int64) bool {
	p := d.sites[d.owner]
	if p.down && now-p.since >= 525 && now-d.lastOK >= 525 {
		return true
	}
	if now-d.lastOK < 800 {
		return false
	}
	for _, w := range d.writes {
		if now-w.admitted >= 800 {
			return true
		}
	}
	return false
}

func (d *snapshotDirector) reconcile(now int64) {
	if d.stalled(now) {
		for _, id := range d.order {
			if id != d.owner && d.ready(id) {
				d.promote(id, now)
				return
			}
		}
	}
	if d.target == "" {
		return
	}
	if d.sites[d.target].down || (d.drain && now >= d.by) {
		d.target, d.drain = "", false
		return
	}
	if d.ready(d.target) {
		if len(d.writes) == 0 {
			d.promote(d.target, now)
			return
		}
		if !d.drain {
			d.drain, d.by = true, now+1000
		}
	}
}

func (d *snapshotDirector) Step(e Event) Reply {
	s := d.sites[e.Region]
	out := Reply{}
	switch e.Kind {
	case "probe":
		if s.down == e.Healthy {
			s.down, s.since = !e.Healthy, e.Now
		}
	case "write":
		if e.Region == d.owner && !d.drain {
			d.writes[e.ID] = inFlight{region: e.Region, key: e.Key, value: e.Value, generation: d.lease, admitted: e.Now}
			out.Accepted = true
		}
	case "arrive":
		if w, ok := d.writes[e.ID]; ok && w.region == e.Region && w.generation == d.lease {
			w.prepared = true
			d.writes[e.ID] = w
		}
	case "return":
		if w, ok := d.writes[e.ID]; ok && w.region == e.Region && w.prepared && w.generation == d.lease && e.Region == d.owner {
			delete(d.writes, e.ID)
			d.head++
			s.image.kv[w.key], s.image.rev = w.value, d.head
			d.lastOK, out.Committed = e.Now, true
		}
	case "capture":
		d.copies[e.ID] = s.image.copy()
	case "install":
		if img, ok := d.copies[e.ID]; ok && img.rev > s.image.rev {
			s.image = img.copy()
		}
	case "read":
		v, ok := s.image.kv[e.Key]
		out.Read = &Reading{Found: ok, Value: v, Current: s.image.rev == d.head}
	case "move":
		if e.Region == d.owner {
			d.target, d.drain = "", false
		} else if e.Region != d.target {
			d.target, d.drain = e.Region, false
		}
	}
	d.reconcile(e.Now)
	out.Primary = d.owner
	return out
}
