# Keep scheduled jobs from running twice

Several local workers run our periodic jobs. If a worker goes quiet, another
must be able to finish its run. The old worker may still wake up and report
back. It shouldn't be able to renew the lease or change the outcome once its
lease is gone. Make the prototype reliable enough to run unattended. It should
build directly with `go build .`, using only the Go standard library.

Keep the starter's subcommands, flags and machine-readable output. All workers
sharing a `--state` directory see the same schedule. Treat `--now-ms` on write
commands as the clock: equal times are allowed, but don't go back before the
last successful write. Unsuccessful commands should exit nonzero, explain the
problem on stderr and leave the schedule alone.

The first run is due one interval after registration; its scheduled time
identifies the run. A tick should catch up on missed intervals, including a
run due right now, without creating duplicates when retried. Repeating a
registration with the same settings shouldn't restart the schedule or forget
its history; changing the settings under an existing ID is an error.

A run has at most one current lease. Grant a newer fencing token each time
work is handed out for a job, even across different runs. Only the matching
worker and token can report against a still-live lease. A heartbeat refreshes
the lease from the supplied time. At the expiry time the run is eligible for
handoff, not for a late report. Completion and failure both settle a run for
good. For a job that forbids overlap, finish older outstanding runs before
starting newer ones. Other jobs can make progress independently, and jobs that
allow overlap can have different runs active at once. The supervisor owns the
lease and run record; workers are responsible for the job's external work.

Workers may race to tick the clock, acquire a run, report a result or inspect
the schedule. Don't lose accepted changes or show a mixed view. After a
process dies, retain everything already acknowledged, recover unfinished
writes without manual cleanup and let workers continue. Keep `verify` useful
as a check that the stored schedule is sound. Keep the `--debug-pause-ms`
hook on writes: print `debug-pause` on stderr and wait inside the write, after
preparing the update but before making it visible or reporting success.
