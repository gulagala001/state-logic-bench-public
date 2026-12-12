# Operational basis (not exported)

* The [Kubernetes Job documentation](https://kubernetes.io/docs/concepts/workloads/controllers/job/#handling-pod-and-container-failures)
  warns that even a Job with one completion and parallelism one can start the
  same program twice. Replacing a failed worker does not by itself provide
  exactly-once business effects.
* [How to do distributed locking](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html)
  describes a paused lease holder and the related case of a delayed write
  packet: excluding a client at dispatch time does not fence the storage sink.

This exercise isolates those failure modes in a multi-team incident desk.
The workers, pipes, signals and ledger appends are real and local; holding a
worker output in transit models delivery delay. Grading covers worker loss,
not durable recovery from loss of the coordinator or the ledger host.
