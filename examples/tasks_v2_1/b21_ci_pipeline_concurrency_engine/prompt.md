# Keep CI pipelines moving without colliding

Implement `PipelineController` in `solution.py`. CI runs may arrive while earlier runs are building, deploying, waiting for a human, or winding down. Design a controller that makes safe use of the physical runner pool without making unrelated work wait.

**Runs.** Each fresh trigger names a new run and supplies a DAG with job IDs local to that run; jobs need not be listed in dependency order. Start jobs only after all their prerequisites succeed. Keep independent work running in parallel whenever eligible work and runner capacity are available. Redelivery of a `trigger_id` or operator `cmd_id` must not repeat its effects.

**Concurrency.** Only one physical runner may use a concurrency group at a time. A new run with `cancel_in_progress` on a grouped job supersedes older runs with unfinished work in that group, including jobs that haven't started: withdraw all unfinished work in those older runs, not just the grouped job. Leave already finished work and unrelated runs alone.

**Artifacts.** Jobs needing the same cache key must not build it twice at the same time. Reuse a successfully built artifact without launching another physical build, but still honor dependencies and approvals. An abandoned build holds its cache key while it winds down: don't start a replacement for that key until the old runner has actually exited. Pass a job's cache key when launching its runner.

**Operators.** An approval-gated job needs an explicit `approve_job` for that run and job; approval can arrive before its prerequisites finish. A `deny_job` on a pending approval fails the job. A denial or fatal failure also fails jobs that depend on it, not unrelated branches or runs. Retry an otherwise eligible job after a runner failure marked `error="transient"`, but bound retries so persistent failures eventually settle.

**Stopping.** `cancel_run` withdraws that run's unfinished work. `drain` withdraws all unfinished work and ignores incoming triggers until `resume_accepting`; resume does not resurrect ignored or withdrawn runs. Request stops on active runners. A stop request doesn't release a runner slot, group, or cache key: wait for `stopped`, even if a late completion arrives first. The runner service can terminate even a silent job and will acknowledge its exit. Ignore reports from withdrawn or retired attempts except the stop acknowledgement. Reap indefinitely silent runners in bounded virtual time, fail their jobs, and let other work proceed. Choose your own timeout policy.

**Visibility.** Publish snapshots through `emit_pipeline_state`, with `runs[run_id][job_id]` containing a `status` and, for a successful build or cache hit with an artifact, its `artifact` verbatim. Keep accepted jobs and their terminal outcomes visible (`succeeded`, `failed`, or `cancelled`). Choose how to describe work still in progress.

**Boundary.** Use only the standard library and the external interface in `contract.py`, never the world's internals. The world supplies monotonic virtual-clock ticks, and several inputs may arrive between ticks. How the controller coordinates work behind these ports is up to you.
