# Rotating log relay: provenance and limits

This is an original Go engineering task authored on 2026-12-12 (the task's
`origin_date`), not an upstream patch, a claim about the age of its underlying
mechanisms or a claim that Filebeat's interface looks like this one.

* [elastic/beats #39732, opened 2024-05-24](https://github.com/elastic/beats/issues/39732):
  a writer appends and rotates before the collector has caught up. Looking
  only at the new active file can lose the unread suffix of the old one.
* [elastic/beats #50738, opened 2026-05-15](https://github.com/elastic/beats/issues/50738):
  slow downstream acknowledgement and reader reopen can disagree on how
  much has been delivered. An observed byte position isn't an acknowledgement.
* [Elastic's rotation guidance](https://www.elastic.co/docs/reference/beats/filebeat/file-log-rotation)
  explains why readers need to include rotated files and why copy/truncate
  is a different problem.

Here, a pull client makes backpressure observable without a real log cluster.
The sources stay on one filesystem, remain available, and rotate by rename.
This permits both lazy tailing with durable positions and eager spooling.
There is no hidden order across different generations and no power-loss,
deletion, copy/truncate or multi-host failover assumption.
