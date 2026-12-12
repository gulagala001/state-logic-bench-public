package main

// A node only sees its own identity and the founding voting membership. It
// may be started before it joins that membership. IDs identify physical hosts.
type Config struct {
	ID      string   `json:"id"`
	Initial []string `json:"initial"`
}

// Only the envelope is interpreted by the network. It can replay previously
// sent packets verbatim, but cannot forge a sender or alter the body.
type Packet struct {
	From string `json:"from"`
	To   string `json:"to"`
	Data []byte `json:"data"`
}

// Requests are "read" or "write" a string key (writes replace its value), or
// "resize" to the supplied complete nonempty voter set of provisioned hosts.
// IDs identify invocations; clients can abandon a pending call and try again
// with a fresh ID. An abandoned request may already have taken effect.
type Request struct {
	ID      string   `json:"id"`
	Op      string   `json:"op"`
	Key     string   `json:"key"`
	Value   string   `json:"value"`
	Members []string `json:"members"`
}

// At most one of Client and Packet is present. With neither present this
// is just a virtual clock observation. Now is monotonic (milliseconds).
type Event struct {
	Now    int64    `json:"now"`
	Client *Request `json:"client"`
	Packet *Packet  `json:"packet"`
}

// A result completes a request received at this node. OK asserts successful
// linearizable completion; !OK is an explicit refusal with no success claim.
// For successful reads Found distinguishes a missing key from an empty value.
type Result struct {
	ID    string `json:"id"`
	OK    bool   `json:"ok"`
	Found bool   `json:"found"`
	Value string `json:"value"`
}

// View is this node's locally applied data and membership, not a client read.
// It may lag. During resize it may report an intermediate voting membership.
type View struct {
	Values  map[string]string `json:"values"`
	Members []string          `json:"members"`
}

// Disk is the node's entire local durable image. The host atomically replaces
// it before releasing the packets/results from this step. Nil means unchanged.
// The host can restart a fresh process using only the last durable image.
type Effects struct {
	Packets []Packet `json:"packets"`
	Results []Result `json:"results"`
	Disk    []byte   `json:"disk"`
	View    View     `json:"view"`
}

// Implement NewNode(Config, []byte) Node in solution.go. The byte slice is nil
// on a blank disk. Use only these effects for IO; no shared state, external
// storage, real clock, or network. Calls on one node are serial; many client
// requests can overlap. Packet.From on outgoing packets may be left empty.
type Node interface {
	Step(Event) Effects
}
