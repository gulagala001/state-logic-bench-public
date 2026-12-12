# Domain provenance (not part of the contestant export)

- **Historical scheduler handoff bug (2024):** In
  [Apache Airflow issue #39088](https://github.com/apache/airflow/issues/39088),
  an operator reported that during a rollout, a replacement scheduler reset
  running tasks and their Kubernetes worker pods were terminated. The
  [merged fix, PR #39406](https://github.com/apache/airflow/pull/39406), explains
  how an adoption retry after a database error could reset tasks whose pods
  had already been adopted. The lesson for this task is that recovery must
  account for an ownership handoff that may already have taken effect despite
  an error. Airflow fixed the adoption retry; it did not add fencing tokens.
- [Airflow's scheduler](https://airflow.apache.org/docs/apache-airflow/stable/administration-and-deployment/scheduler.html)
  describes why concurrent schedulers serialize the decision to enqueue work:
  dependency readiness alone does not protect pool and concurrency limits.
- [Kubernetes leases](https://kubernetes.io/docs/concepts/architecture/leases/)
  motivate renewable worker ownership. [Kleppmann's fencing example](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html)
  shows why lease expiry alone is not sufficient: a paused writer can resume
  after its successor, so the resource also needs a monotonically increasing fence.
- [AWS's transactional outbox pattern](https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html)
  motivates recording publication intent durably before making a separate
  network call. In this task the sink is irreversible and exposes a receipt;
  the scheduler must reconcile an ambiguous reply, not assume resends are safe.

This is a small build-farm coordinator, not an Airflow or Kubernetes API clone.
