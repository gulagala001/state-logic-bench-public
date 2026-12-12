package main

type Config struct {
	Partitions []string `json:"partitions"`
	TTL        int64    `json:"ttl"`
}

type Event struct {
	Op            string `json:"op"`
	Node          string `json:"node"`
	Session       uint64 `json:"session"`
	Partition     string `json:"partition"`
	Epoch         uint64 `json:"epoch"`
	Target        string `json:"target"`
	TargetSession uint64 `json:"target_session"`
	At            int64  `json:"at"`
}

type Reply struct {
	Accepted bool
	Lease    *Lease
	Snapshot *Snapshot
}

type Lease struct {
	Epoch     uint64 `json:"epoch"`
	ExpiresAt int64  `json:"expires_at"`
}

type Snapshot struct {
	Now        int64                    `json:"now"`
	Members    map[string]MemberView    `json:"members"`
	Partitions map[string]PartitionView `json:"partitions"`
}

type MemberView struct {
	Session uint64 `json:"session"`
	Load    int    `json:"load"`
}

type PartitionView struct {
	Owner         string `json:"owner"`
	OwnerSession  uint64 `json:"owner_session"`
	Epoch         uint64 `json:"epoch"`
	ExpiresAt     int64  `json:"expires_at"`
	Revoking      bool   `json:"revoking"`
	Target        string `json:"target"`
	TargetSession uint64 `json:"target_session"`
	ReservedUntil int64  `json:"reserved_until"`
}

type Arbiter interface {
	Apply(Event) Reply
}
