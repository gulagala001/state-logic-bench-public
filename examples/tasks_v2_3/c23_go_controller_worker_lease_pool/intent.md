# Run a worker pool without losing or duplicating work

We run a job controller and separate worker processes on a small build farm.
Keep the starter's CLI, controller HTTP API, and external result sink contract.
Workers are assigned to a queue and must not take work from another queue.
A slow result write must not stall unrelated jobs or the controller's admin API.

Submitting a job acknowledges acceptance, not completion. Keep acknowledged
jobs and terminal receipts across controller restarts, even with workers still up.
An exact repeat of a submission returns its current job; changing its details
under the same ID is a conflict, even if the new submission is for another tenant.
A job must spend its requested time executing before publishing its payload hash.

A healthy worker should keep its assignment through long work or slow I/O.
If it dies or freezes, another worker must eventually be able to finish the job.
The old worker can wake up later, and even a request it already sent can arrive
late. Neither should write a second result or undo a newer outcome.

A result write is irreversible. A lost response is not evidence it failed.
The final receipt must agree with what the sink actually recorded, including
after a restart or a temporary sink outage. Don't leave accepted work stranded.
A queued job can be canceled without reaching the sink. Cancel running work
if the result has not committed; if it already committed, keep that result.
Terminal jobs must stay terminal.
