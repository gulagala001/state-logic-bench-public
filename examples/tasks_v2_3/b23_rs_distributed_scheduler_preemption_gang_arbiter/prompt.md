# Keep a shared training cluster moving without breaking gangs
Build the scheduling controller in `src/lib.rs` for a shared cluster running both distributed training and short jobs.
A distributed job needs its entire crew on distinct machines with enough CPU and accelerator capacity for every worker. Half a crew holding slots while it waits for the rest is not useful work.
Urgent jobs should be able to displace less important work, but workers normally need time to checkpoint before giving up their slots.
Never promise the same physical capacity to two tenants. If checkpointing stalls, urgent work still has to make progress without assuming a silent worker has stopped.
A worker machine can vanish without a shutdown notice. Surviving pieces of a broken training run must not tie up healthy machines indefinitely.
A machine can come back while the network is still delivering old heartbeats and worker receipts. A broken or replaced run must not be reported as a successful run.
A job succeeds only when its entire current crew finishes. Interrupted jobs should get another chance when the cluster can run them.
A stream of short jobs cannot keep a feasible large job waiting forever, but unrelated short work should still use spare capacity while a large job waits.
Avoid disrupting healthy work that cannot help make room. Slow but responsive workers should keep their slots when no urgent work needs them.
`src/contract.rs` is the cluster boundary; the host supplies the physical controls and virtual time. Use Rust and the standard library only.
