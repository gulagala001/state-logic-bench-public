Build the dispatch desk for incident-response jobs submitted by teams across a company.
A job ID names one incident action. Concurrent submissions and later retries of the same ID must not start duplicate work.
Run jobs on the supplied worker processes. A finished job must leave exactly one result in the incident ledger.
If a worker exits or stops sending heartbeats, get the job finished by a healthy replacement.
A replacement needs a fresh lease. Once a worker is superseded, its result must never land, even if already in transit.
Do not replace a healthy worker just because delivery is slow. Other jobs must be able to finish while it waits.
Clients can withdraw an active job. Only one withdrawal may succeed, and it must leave no ledger result, even if a worker already sent one.
Once a result has landed, withdrawal must fail and the job must remain completed. Neither completion nor withdrawal can be undone by resubmission.
Clients must be able to tell whether a job is unknown, active, completed, or withdrawn.
When the desk closes, no worker may be left running or waiting to be reaped, and no result still in transit may land afterward.
Handle worker loss while the desk and ledger are running; recovery from loss of the desk or ledger is out of scope.
Implement `NewCoordinator` in `solution.go` using the concurrent client, worker, and ledger ports in `contract.go`.
