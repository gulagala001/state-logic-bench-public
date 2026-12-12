//! The storage host supplies immutable tables, asynchronous workers and virtual time.
pub type FileId = u64;
pub type JobId = u64;
pub type SnapshotId = u64;

#[derive(Clone, Debug)]
pub struct Config {
    pub l0_capacity: usize,
    pub worker_slots: usize,
    /// Inactivity budget on the host clock. Scoped reads and check-ins are activity.
    pub snapshot_idle: u64,
}

/// Inclusive, lexicographic key bounds for an operator's urgent maintenance request.
#[derive(Clone, Debug)]
pub struct Span {
    pub first: String,
    pub last: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Record {
    pub seq: u64,
    pub key: String,
    pub value: Option<String>,
}

#[derive(Clone, Debug)]
pub struct Table {
    pub id: FileId,
    pub level: u32,
    pub records: Vec<Record>,
}

#[derive(Clone, Debug)]
pub enum Event {
    Write { key: String, value: Option<String> },
    Open { snapshot: SnapshotId },
    Read { snapshot: Option<SnapshotId>, key: String },
    Renew { snapshot: SnapshotId },
    Close { snapshot: SnapshotId },
    Maintain { urgent: Option<Span> },
    Cancel { job: JobId },
    Finished { job: JobId, output: Option<FileId>, ok: bool },
    /// Monotonic virtual time, starting at zero.
    Clock { now: u64 },
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Reply {
    Idle,
    Written,
    Busy,
    Opened,
    Value(Option<String>),
    Gone,
}

pub trait World {
    /// The visible tables, possibly including preexisting disk data at startup.
    fn manifest(&self) -> Vec<Table>;
    /// The latest committed write sequence, even if its record was reclaimed.
    fn sequence(&self) -> u64;
    fn exists(&self, file: FileId) -> bool;
    /// Flush the incoming write into a new visible L0 file; None is a tombstone.
    fn flush(&mut self, key: &str, value: Option<&str>);
    /// Submit an asynchronous merge of immutable input files to a positive level.
    /// The worker copies only the selected input sequences; an empty selection produces no file.
    fn start(&mut self, inputs: &[FileId], level: u32, keep: &[u64]) -> JobId;
    /// Request a stop and release the worker slot; a late delivery is still possible.
    fn cancel(&mut self, job: JobId);
    /// Atomically edit visibility; this neither validates the worker's result nor unlinks files.
    fn edit(&mut self, remove: &[FileId], add: Option<FileId>);
    fn unlink(&mut self, file: FileId);
}
