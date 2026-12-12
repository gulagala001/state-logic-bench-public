# Domain provenance (not part of the contestant export)

- [Ongaro and Ousterhout, *In Search of an Understandable Consensus Algorithm*, §5](https://raft.github.io/raft.pdf)
  distinguishes a leader's term and the committed log prefix from entries
  that have merely been appended. Here an operator supplies the generation;
  the exercise has no election, majority quorum or Raft wire protocol.
- [Kafka KIP-101](https://cwiki.apache.org/confluence/display/KAFKA/KIP-101+-+Alter+Replication+Protocol+to+use+Leader+Epoch+rather+than+High+Watermark+for+Truncation)
  documents scenarios in which leader changes coupled with watermark-based
  truncation can lose records or diverge. The [Kafka 3.8.1 epoch request](https://github.com/apache/kafka/blob/3.8.1/clients/src/main/resources/common/message/OffsetForLeaderEpochRequest.json)
  explicitly describes fencing requests from replicas with old metadata.
- [etcd issue #11220](https://github.com/etcd-io/etcd/issues/11220) reports
  a node unable to start after a host power cycle because of a WAL CRC mismatch.
  [etcd v3.5.17 WAL repair](https://github.com/etcd-io/etcd/blob/v3.5.17/server/wal/repair.go)
  illustrates the distinction between an incomplete final write and damage
  that is not safe to truncate. The fixture injects bounded tail damage and
  process faults; it does not reproduce a storage controller or power loss.

The sources were checked online on 2026-11-27. For benchmark context, the
[FeatureBench paper](https://arxiv.org/abs/2602.10975) reports 11.0% resolved
for Claude 4.5 Opus on its feature-oriented tasks; this motivates grading the
working feature across processes, not a claim of model scores on this task.
