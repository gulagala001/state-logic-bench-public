package main

// The director is a single trusted decision point; the regional stores and
// transport it manages are separate. The host models their interactions, not
// loss of the director itself. Regions start healthy with empty stores.
// Names are distinct and nonempty, the primary is a member, and any event
// carrying a region names a member.
type Config struct {
	Regions []string `json:"regions"`
	Primary string   `json:"primary"`
}

// Now is monotonic virtual time in milliseconds. An unhealthy probe is
// advisory; a region can still get traffic, and green probes do not imply
// that writes can make the round trip.
//
// Kind and the external facts it carries:
//
//	clock: time passed, even if the other channels are silent.
//	probe: the latest health observation for Region (Healthy).
//	write: a client asks Region to set Key to Value; ID is a fresh invocation.
//	arrive / return: that write reaches the regional store / its local result
//	  returns to the director (Region, ID). The transport can delay, lose or
//	  duplicate either leg. A return can only follow an arrival. Local work
//	  without a confirmed return is tentative. Retries use new invocation IDs.
//	capture / install: replication captures a point-in-time copy at Region / a
//	  previously captured copy reaches Region (ID identifies the copy, separate
//	  from write IDs). Installs can be delayed, reordered and repeated, including
//	  delivery of one copy to several regions. No copying occurs by other means.
//	read: a client asks Region for its local confirmed value of Key, without
//	  synchronously reaching another region. The request itself reaching the
//	  director is evidence that the local read channel is available.
//	move: an operator would like Region to take over gracefully.
type Event struct {
	Now     int64  `json:"now"`
	Kind    string `json:"kind"`
	Region  string `json:"region"`
	ID      string `json:"id"`
	Key     string `json:"key"`
	Value   string `json:"value"`
	Healthy bool   `json:"healthy"`
}

type Reading struct {
	Found   bool   `json:"found"`
	Value   string `json:"value"`
	Current bool   `json:"current"` // false means a historical answer, not a current value
}

type Reply struct {
	Primary   string   `json:"primary"`   // authority after this event; empty if no owner
	Accepted  bool     `json:"accepted"`  // write only: admitted, not yet a client success
	Committed bool     `json:"committed"` // return only: new client success for that invocation
	Read      *Reading `json:"read"`      // read only; nil is unavailable
}

// Implement NewDirector(Config) Director in solution.go (package main). The
// host serializes Step calls, but both writes and replication transfers may
// overlap across steps. Use this boundary only: no real clock, external I/O,
// shared state between directors, or func main.
type Director interface {
	Step(Event) Reply
}
