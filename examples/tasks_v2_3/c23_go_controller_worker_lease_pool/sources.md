# Domain provenance (not part of the contestant export)

- [Kubernetes client-go leader election, v0.31.0](https://github.com/kubernetes/client-go/blob/v0.31.0/tools/leaderelection/leaderelection.go)
  explicitly does not guarantee that only one client is acting as leader
  (“fencing”). Assignment and exclusion at a resource are different promises.
  This is why the exercise distinguishes a controller's notion of ownership
  from a sink's decision to accept a write.
- [Nomad job specification: `disconnect`](https://developer.hashicorp.com/nomad/docs/job-specification/disconnect)
  documents replacing an allocation on a disconnected client and reconciling
  the original and replacement when the client reconnects. The original can
  be alive after a replacement has started; this is not just a crash case.
- [Temporal Activity Definition: Idempotency](https://docs.temporal.io/activity-definition#idempotency)
  describes a worker that performs an Activity successfully but crashes before
  notifying the service. The event history then has no completion and the
  Activity can run again, so a non-idempotent effect can be duplicated.

- [Nomad issue #15069](https://github.com/hashicorp/nomad/issues/15069) reports
  missing system-job allocations after a client failure and restart. It is a
  real example of the liveness symptom exercised by orphan takeover, not a
  claim that Nomad uses this task's controller or sink protocol.

On 2026-11-27 the pinned client-go raw source, the Nomad documentation and
Temporal's Activity Definition and the Nomad issue were fetched successfully
and their relevant passages checked. This task uses a single controller and a
separate receipt service; its HTTP fixture and fault schedule are not the APIs
or an incident replay of any of the projects above.

For benchmark context, the [FeatureBench paper](https://arxiv.org/abs/2602.10975)
was also checked live: it reports 11.0% resolved for Claude 4.5 Opus on
complex feature development. That result motivates testing a runnable feature
across interacting components rather than asserting a difficulty score for this task.
