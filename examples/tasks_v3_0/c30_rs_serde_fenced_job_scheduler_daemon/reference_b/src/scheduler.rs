use std::collections::HashMap;
use std::io;
use std::path::Path;
use std::sync::{Condvar, Mutex, MutexGuard};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::snapshot::Snapshot;

#[derive(Debug)]
pub struct Error(pub u16, pub &'static str);

type Result<T> = std::result::Result<T, Error>;
const UNKNOWN_JOB: Error = Error(404, "unknown job");
const STALE_LEASE: Error = Error(409, "lease is not current");
const STORAGE_UNAVAILABLE: Error = Error(503, "scheduler storage unavailable");

#[derive(Clone, Deserialize, PartialEq, Serialize)]
pub struct Submission {
    idempotency_key: String,
    #[serde(default)]
    parents: Vec<String>,
    group: Option<String>,
    group_limit: Option<u64>,
    #[serde(default)]
    payload: Value,
}

#[derive(Deserialize)]
pub struct Claim {
    worker_id: String,
    lease_ms: u64,
}

#[derive(Serialize)]
pub struct Grant {
    job_id: String,
    fencing_token: u64,
    lease_ms: u64,
    payload: Value,
}

#[derive(Deserialize)]
pub struct Heartbeat {
    worker_id: String,
    fencing_token: u64,
    lease_ms: u64,
}

#[derive(Deserialize)]
pub struct Completion {
    worker_id: String,
    fencing_token: u64,
    output: Value,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Receipt {
    pub job_id: String,
    fencing_token: u64,
    output: Value,
}

#[derive(Clone, Deserialize, Serialize)]
struct Lease {
    worker: String,
    fence: u64,
    expires_at_ms: u64,
}

impl Lease {
    fn is_live(&self, now: u64) -> bool {
        now < self.expires_at_ms
    }

    fn belongs_to(&self, worker: &str, now: u64) -> bool {
        self.worker == worker && self.is_live(now)
    }
}

#[derive(Clone, Deserialize, Serialize)]
struct Publication {
    receipt: Receipt,
    confirmed: bool,
}

#[derive(Clone, Deserialize, Serialize)]
struct Job {
    submission: Submission,
    // Retain the most recent grant even beyond expiry and publication. An
    // expired grant is naturally idle, but still supplies the next fence.
    lease: Option<Lease>,
    publication: Option<Publication>,
}

impl Job {
    fn occupies_slot(&self, now: u64) -> bool {
        match &self.publication {
            Some(publication) => !publication.confirmed,
            None => self.lease.as_ref().is_some_and(|lease| lease.is_live(now)),
        }
    }

    fn succeeded(&self) -> bool {
        self.publication.as_ref().is_some_and(|p| p.confirmed)
    }

    fn live_lease(&self, worker: &str, now: u64) -> Result<&Lease> {
        self.lease
            .as_ref()
            .filter(|lease| lease.belongs_to(worker, now))
            .ok_or(STALE_LEASE)
    }

    fn status(&self, now: u64) -> &'static str {
        if self.succeeded() {
            "succeeded"
        } else if self.publication.is_some() {
            "publishing"
        } else if self.occupies_slot(now) {
            "leased"
        } else {
            "queued"
        }
    }
}

#[derive(Clone, Default, Deserialize, Serialize)]
struct Table {
    // The append-only order of job *identities* is stable in each snapshot.
    // Jobs are never deleted, so the slot supplies a unique, URL-safe ID.
    jobs: Vec<Job>,
}

fn job_id(index: usize) -> String {
    format!("j-{index}")
}

fn job_index(id: &str) -> Option<usize> {
    let digits = id.strip_prefix("j-")?;
    if (digits.len() > 1 && digits.starts_with('0')) || !digits.bytes().all(|b| b.is_ascii_digit())
    {
        return None;
    }
    digits.parse().ok()
}

fn now_ms() -> Result<u64> {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()
        .and_then(|t| u64::try_from(t.as_millis()).ok())
        .ok_or(Error(503, "wall clock unavailable"))
}

fn deadline(now: u64, duration: u64) -> Result<u64> {
    now.checked_add(duration)
        .filter(|&until| until > now)
        .ok_or(Error(
            400,
            "lease_ms must be a positive representable duration",
        ))
}

// A candidate table is made visible only after its snapshot is durable.
// NoChange also lets idempotency hits and idle claims avoid writes.
enum Change<T> {
    Save(T),
    NoChange(T),
}

impl Table {
    fn get(&self, id: &str) -> Option<&Job> {
        job_index(id).and_then(|index| self.jobs.get(index))
    }

    fn get_mut(&mut self, id: &str) -> Result<&mut Job> {
        job_index(id)
            .and_then(|index| self.jobs.get_mut(index))
            .ok_or(UNKNOWN_JOB)
    }

    fn submit(&mut self, request: Submission) -> Result<Change<String>> {
        if let Some((index, job)) = self
            .jobs
            .iter()
            .enumerate()
            .find(|(_, job)| job.submission.idempotency_key == request.idempotency_key)
        {
            return if job.submission == request {
                Ok(Change::NoChange(job_id(index)))
            } else {
                Err(Error(
                    409,
                    "idempotency key already used for a different submission",
                ))
            };
        }
        match (&request.group, request.group_limit) {
            (None, None) => (),
            (Some(group), Some(limit)) if limit > 0 => {
                if self.jobs.iter().any(|job| {
                    job.submission.group.as_ref() == Some(group)
                        && job.submission.group_limit != Some(limit)
                }) {
                    return Err(Error(409, "inconsistent group limit"));
                }
            }
            _ => {
                return Err(Error(
                    400,
                    "group and positive group_limit must be specified together",
                ));
            }
        }
        if request
            .parents
            .iter()
            .any(|parent| self.get(parent).is_none())
        {
            return Err(Error(400, "unknown parent job"));
        }
        let id = job_id(self.jobs.len());
        self.jobs.push(Job {
            submission: request,
            lease: None,
            publication: None,
        });
        Ok(Change::Save(id))
    }

    fn claim(&mut self, request: Claim) -> Result<Change<Option<Grant>>> {
        let now = now_ms()?;
        let expires_at_ms = deadline(now, request.lease_ms)?;
        let mut occupied = HashMap::<&str, u64>::new();
        for job in &self.jobs {
            if let Some(group) = job
                .submission
                .group
                .as_deref()
                .filter(|_| job.occupies_slot(now))
            {
                *occupied.entry(group).or_default() += 1;
            }
        }
        let eligible = self.jobs.iter().position(|job| {
            job.publication.is_none()
                && !job.occupies_slot(now)
                && job
                    .submission
                    .parents
                    .iter()
                    .all(|id| self.get(id).is_some_and(Job::succeeded))
                && job
                    .submission
                    .group
                    .as_deref()
                    .zip(job.submission.group_limit)
                    .is_none_or(|(group, limit)| occupied.get(group).copied().unwrap_or(0) < limit)
        });
        let Some(index) = eligible else {
            return Ok(Change::NoChange(None));
        };
        let job = &mut self.jobs[index];
        let fence = job
            .lease
            .as_ref()
            .map_or(0, |lease| lease.fence)
            .checked_add(1)
            .ok_or(Error(503, "fencing token space exhausted"))?;
        job.lease = Some(Lease {
            worker: request.worker_id,
            fence,
            expires_at_ms,
        });
        Ok(Change::Save(Some(Grant {
            job_id: job_id(index),
            fencing_token: fence,
            lease_ms: request.lease_ms,
            payload: job.submission.payload.clone(),
        })))
    }

    fn heartbeat(&mut self, id: &str, request: Heartbeat) -> Result<Change<()>> {
        let job = self.get_mut(id)?;
        if job.publication.is_some() {
            return Err(STALE_LEASE);
        }
        let now = now_ms()?;
        let extension = deadline(now, request.lease_ms)?;
        let lease = job.live_lease(&request.worker_id, now)?;
        if request.fencing_token != lease.fence {
            return Err(STALE_LEASE);
        }
        if extension <= lease.expires_at_ms {
            return Ok(Change::NoChange(()));
        }
        job.lease.as_mut().unwrap().expires_at_ms = extension;
        Ok(Change::Save(()))
    }

    fn complete(&mut self, id: &str, request: Completion) -> Result<Change<()>> {
        let job = self.get_mut(id)?;
        let receipt = Receipt {
            job_id: id.to_owned(),
            fencing_token: request.fencing_token,
            output: request.output,
        };
        if let Some(publication) = &job.publication {
            let same_worker = job
                .lease
                .as_ref()
                .is_some_and(|lease| lease.worker == request.worker_id);
            return if same_worker && publication.receipt == receipt {
                Ok(Change::NoChange(()))
            } else {
                Err(STALE_LEASE)
            };
        }
        let lease = job.live_lease(&request.worker_id, now_ms()?)?;
        if lease.fence != request.fencing_token {
            return Err(STALE_LEASE);
        }
        job.publication = Some(Publication {
            receipt,
            confirmed: false,
        });
        Ok(Change::Save(()))
    }

    fn confirm_receipt(&mut self, receipt: &Receipt) -> Result<Change<()>> {
        let job = self.get_mut(&receipt.job_id)?;
        let publication = job
            .publication
            .as_mut()
            .filter(|p| &p.receipt == receipt)
            .ok_or(Error(409, "receipt does not match accepted output"))?;
        if publication.confirmed {
            return Ok(Change::NoChange(()));
        }
        publication.confirmed = true;
        Ok(Change::Save(()))
    }
}

struct Live {
    table: Table,
    uncertain: bool,
}

pub struct Scheduler {
    snapshot: Snapshot,
    live: Mutex<Live>,
    changed: Condvar,
}

impl Scheduler {
    pub fn open(path: &Path) -> io::Result<Self> {
        let (snapshot, table) = Snapshot::open(path)?;
        Ok(Self {
            snapshot,
            live: Mutex::new(Live {
                table,
                uncertain: false,
            }),
            changed: Condvar::new(),
        })
    }

    fn lock(&self) -> Result<MutexGuard<'_, Live>> {
        let guard = self.live.lock().map_err(|_| STORAGE_UNAVAILABLE)?;
        if guard.uncertain {
            return Err(STORAGE_UNAVAILABLE);
        }
        Ok(guard)
    }

    fn update<T>(&self, change: impl FnOnce(&mut Table) -> Result<Change<T>>) -> Result<T> {
        let mut live = self.lock()?;
        let mut candidate = live.table.clone();
        match change(&mut candidate)? {
            Change::NoChange(answer) => Ok(answer),
            Change::Save(answer) => {
                if let Err(failure) = self.snapshot.install(&candidate) {
                    eprintln!("could not persist scheduler snapshot: {}", failure.error);
                    live.uncertain = failure.installed;
                    if live.uncertain {
                        self.changed.notify_one();
                    }
                    return Err(STORAGE_UNAVAILABLE);
                }
                live.table = candidate;
                self.changed.notify_one();
                Ok(answer)
            }
        }
    }

    pub fn health(&self) -> Result<()> {
        drop(self.lock()?);
        Ok(())
    }

    pub fn state(&self, id: &str) -> Result<&'static str> {
        let live = self.lock()?;
        Ok(live.table.get(id).ok_or(UNKNOWN_JOB)?.status(now_ms()?))
    }

    pub fn submit(&self, request: Submission) -> Result<String> {
        self.update(|table| table.submit(request))
    }

    pub fn claim(&self, request: Claim) -> Result<Option<Grant>> {
        self.update(|table| table.claim(request))
    }

    pub fn heartbeat(&self, id: &str, request: Heartbeat) -> Result<()> {
        self.update(|table| table.heartbeat(id, request))
    }

    pub fn complete(&self, id: &str, request: Completion) -> Result<()> {
        self.update(|table| table.complete(id, request))
    }

    pub fn confirm_receipt(&self, receipt: &Receipt) -> Result<()> {
        self.update(|table| table.confirm_receipt(receipt))
    }

    pub fn wait_for_backlog(&self) -> Result<Vec<Receipt>> {
        let mut live = self.lock()?;
        loop {
            if live.uncertain {
                return Err(STORAGE_UNAVAILABLE);
            }
            let pending: Vec<_> = live
                .table
                .jobs
                .iter()
                .filter_map(|job| job.publication.as_ref())
                .filter(|publication| !publication.confirmed)
                .map(|publication| publication.receipt.clone())
                .collect();
            if !pending.is_empty() {
                return Ok(pending);
            }
            live = self.changed.wait(live).map_err(|_| STORAGE_UNAVAILABLE)?;
        }
    }
}
