# The print queue that cannot be reset

You maintain the attached LiteQueue library. A print studio uses a separate SQLite
file per installation. Print requests already have callers, queued files and
workers. Each ticket ships before you get the next ticket. Keep your previous
source, tests and notes. Another engineer could take over using only this tree
and the ticket history. Do not rely on conversation memory.

**Deployment.** Python 3.12, standard library, SQLite >=3.35, on local disk.
Edit the package under `src/`; that directory is deployed as-is. There is no
install hook or manual conversion. An installation is one file (with normal
SQLite journals); opening it must upgrade it in place, including after a
process restart. Multiple clients with separate LiteQueue instances, possibly
in separate processes, may use one installation. During a deployment the old
processes shut down first, but clients keep their receipts and retry later.
Do not delete or regenerate the queue. Keep old and new IDs, opaque string
payloads, timestamps, statuses, FIFO-by-message-ID order, capacity and any
promises made to existing callers. Only the changes explicitly requested in a
later ticket supersede earlier behavior.

**What counts.** Users call the public Python API. Preserve the existing message
attributes, return types, get/peek/list and count semantics. New operations must
take effect atomically and survive reopening. Simultaneous operations must look
like some serial order respecting calls that already finished. Recovery is from
a killed process, not loss of power. A caller may lose a reply even after commit.
No partial writes, double delivery of one claim, phantom work or unrequested
removal. If an operation is rejected, leave the work and its receipts alone.
Writes through put and the new methods inside an explicit
`with q.transaction("IMMEDIATE"):` belong to that transaction: the owner sees
its changes; another open client cannot see them before commit. Rollback or
writer death before commit must leave no changes. No requirement to nest pop()
or other explicit transactions. All data is synthetic.

**Scope.** Work offline in this directory. No new dependencies or accessing the
grader. Use `PYTHONPATH=src python3 -m pytest tests` where available or stdlib
tests. Existing tests are development aids, not hidden requirements. In
particular, assertions about internals, exact schemas or APIs superseded by
tickets may go stale; you may update them. Use any internal representation.
No requirement for obsolete SQLite versions, invalid argument types, mixed
versions running simultaneously, or external side effects beyond the queue.
Leave the working files in place. No separate answer format.

Known upstream inconsistency on the untouched base: test_queue_size expects
six after four inserts, one pop and two inserts. The documented ready count
(and test_size_semantics.py) gives five. The latter is the public contract;
do not change the implementation to count locked work. This pre-existing
test failure is not charged to your submissions.
