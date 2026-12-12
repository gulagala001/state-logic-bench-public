# Design and validation notes (not part of the contestant export)

## Production anchors

- [etcd #22764](https://github.com/etcd-io/etcd/issues/22764) reports how consecutive membership changes admitted against a lagging member's view can strand quorum. [etcd/raft #534](https://github.com/etcd-io/raft/issues/534) reproduces a removed leader returning a read index that misses a subsequent commit.
- [HashiCorp Raft #697](https://github.com/hashicorp/raft/issues/697) describes snapshot installation livelock when the snapshot meets a divergent local log; [#721](https://github.com/hashicorp/raft/issues/721) describes how the retained divergence can later surface as never-committed writes.
- [CockroachDB #176067](https://github.com/cockroachdb/cockroach/issues/176067) records a partition nemesis run in which adding a voter timed out waiting for replica catch-up. [#166391](https://github.com/cockroachdb/cockroach/issues/166391) reports circuit breakers staying tripped after a full partition healed, with stale follower reads and no automatic recovery.

These issue reports motivate the combined workload; the exercise is not a reproduction or patch for any one product. It isolates one registry shard, models non-Byzantine hosts with crash/restart and atomic local image replacement, and does not measure production latency, real disk I/O, or physical network throughput. Each host has a separate process. Only packet envelopes and public effects are inspected, not the candidate's RPCs, log format, or disk schema.

## Independent reference designs

- `reference_joint.go` uses a jointly voted transition followed by a stable roster. It stages joining replicas before proposing the transition and tracks individual in-flight replication attempts.
- `reference_single.go` decomposes each target roster into one-voter transitions. It durably agrees on the next step before making it active, so a successor can finish the same plan without proposing a conflicting adjacent roster. Its materialized state and plan are included in snapshots.

Both examples order reads through their replicated logs; their critical difference is how they change voting authority, not how they answer reads. The executable oracle ranks neither mechanism over the other.
