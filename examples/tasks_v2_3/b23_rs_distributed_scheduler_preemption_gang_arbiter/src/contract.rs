//! Physical cluster port. Calls are serialized; times are virtual seconds on one clock.
pub type Node = u64;
pub type Job = u64;
pub type Attempt = u64;

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct Machine {
    pub node: Node,
    pub incarnation: u64,
}

#[derive(Clone, Copy, Debug)]
pub struct Resources {
    pub cpu: u32,
    pub gpu: u32,
}

#[derive(Clone, Copy, Debug)]
pub enum WorkerReport {
    /// Computation finished; its slot stays allocated until the run is closed.
    Finished,
    /// The worker has yielded its slot after a checkpoint request for this run.
    Released,
}

#[derive(Clone, Debug)]
pub enum Event {
    /// A fresh incarnation replaces a machine and revokes its old local allocations.
    /// Incarnations increase per node. A replacement must register before use.
    Join {
        machine: Machine,
        capacity: Resources,
    },
    /// `observed_at` is the original emission time, not the delivery time.
    /// Reports do not establish machine reachability.
    Heartbeat { machine: Machine, observed_at: u64 },
    /// Job IDs are unique; the same submission may be redelivered. Higher is more urgent.
    Submit {
        job: Job,
        width: usize,
        worker: Resources,
        priority: i32,
    },
    /// Reports may be delayed or duplicated, even after a run or machine has been replaced.
    Report {
        job: Job,
        attempt: Attempt,
        machine: Machine,
        report: WorkerReport,
    },
    /// Monotonic cluster time; starts at zero and can advance in jumps.
    Clock { now: u64 },
}

#[derive(Clone, Debug)]
pub enum Action {
    /// Publish a placement as one decision, with one worker per listed machine.
    /// The host allocates the listed slots; it does not fill in missing workers.
    /// Attempt IDs must be fresh for this job.
    Launch {
        job: Job,
        attempt: Attempt,
        machines: Vec<Machine>,
    },
    /// Signal this entire attempt to checkpoint and stop. This frees nothing by itself.
    Checkpoint { job: Job, attempt: Attempt },
    /// Synchronously revoke all remaining allocations of this attempt, without success.
    /// The host guarantees out-of-band fencing even if a machine is partitioned.
    Fence { job: Job, attempt: Attempt },
    /// Close a successfully finished run and free its remaining allocations.
    Complete { job: Job, attempt: Attempt },
}
