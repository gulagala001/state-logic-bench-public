use std::collections::{BTreeMap, HashMap};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Debug)]
pub struct Error(pub u16, pub &'static str);

pub type Result<T> = std::result::Result<T, Error>;

const NOT_FOUND: Error = Error(404, "unknown job");
const NOT_AUTHORIZED: Error = Error(409, "lease is not current");

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
pub struct Submission {
    pub idempotency_key: String,
    #[serde(default)]
    pub parents: Vec<String>,
    pub group: Option<String>,
    pub group_limit: Option<u64>,
    #[serde(default)]
    pub payload: Value,
}

#[derive(Deserialize)]
pub struct Claim {
    pub worker_id: String,
    pub lease_ms: u64,
}

#[derive(Serialize)]
pub struct Grant {
    pub job_id: String,
    pub fencing_token: u64,
    pub lease_ms: u64,
    pub payload: Value,
}

#[derive(Deserialize)]
pub struct Heartbeat {
    pub worker_id: String,
    pub fencing_token: u64,
    pub lease_ms: u64,
}

#[derive(Deserialize)]
pub struct Completion {
    pub worker_id: String,
    pub fencing_token: u64,
    pub output: Value,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Receipt {
    pub job_id: String,
    pub fencing_token: u64,
    pub output: Value,
}

#[derive(Deserialize, Serialize)]
pub struct Lease {
    pub worker_id: String,
    pub fencing_token: u64,
    pub deadline_ms: u64,
}

pub struct Accepted {
    pub worker_id: String,
    pub receipt: Receipt,
}

pub enum Phase {
    Queued,
    Leased(Lease),
    Pending(Accepted),
    Succeeded(Accepted),
}

impl Phase {
    pub fn name(&self) -> &'static str {
        match self {
            Self::Queued => "queued",
            Self::Leased(_) => "leased",
            Self::Pending(_) => "publishing",
            Self::Succeeded(_) => "succeeded",
        }
    }
}

pub struct Job {
    pub submission: Submission,
    pub last_fence: u64,
    pub phase: Phase,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "event", rename_all = "snake_case")]
pub enum Event {
    Submitted {
        job_id: String,
        submission: Submission,
    },
    Claimed {
        job_id: String,
        at_ms: u64,
        lease: Lease,
    },
    Renewed {
        job_id: String,
        at_ms: u64,
        lease: Lease,
    },
    Accepted {
        at_ms: u64,
        worker_id: String,
        receipt: Receipt,
    },
    Published {
        job_id: String,
        fencing_token: u64,
    },
}

#[derive(Default)]
pub struct State {
    // Fixed-width IDs give a stable submission order, including after replay.
    pub jobs: BTreeMap<String, Job>,
    pub keys: HashMap<String, String>,
    group_limits: HashMap<String, u64>,
}

pub fn now_ms() -> Result<u64> {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()
        .and_then(|elapsed| u64::try_from(elapsed.as_millis()).ok())
        .ok_or(Error(503, "wall clock unavailable"))
}

pub fn deadline(at_ms: u64, lease_ms: u64) -> Result<u64> {
    at_ms
        .checked_add(lease_ms)
        .filter(|&end| end > at_ms)
        .ok_or(Error(
            400,
            "lease_ms must give a positive, representable duration",
        ))
}

impl State {
    pub fn next_id(&self) -> String {
        format!("job-{:016x}", self.jobs.len() + 1)
    }

    pub fn job(&self, job_id: &str) -> Result<&Job> {
        self.jobs.get(job_id).ok_or(NOT_FOUND)
    }

    fn occupancy(&self, at_ms: u64) -> HashMap<&str, u64> {
        let mut slots = HashMap::new();
        for job in self.jobs.values() {
            let holds_slot = match &job.phase {
                Phase::Leased(lease) => lease.deadline_ms > at_ms,
                Phase::Pending(_) => true,
                Phase::Queued | Phase::Succeeded(_) => false,
            };
            if holds_slot && let Some(group) = job.submission.group.as_deref() {
                *slots.entry(group).or_default() += 1;
            }
        }
        slots
    }

    fn claimable(&self, job: &Job, at_ms: u64, slots: &HashMap<&str, u64>) -> bool {
        let free = match &job.phase {
            Phase::Queued => true,
            Phase::Leased(lease) => lease.deadline_ms <= at_ms,
            Phase::Pending(_) | Phase::Succeeded(_) => false,
        };
        free && job.last_fence < u64::MAX
            && job.submission.group.as_deref().is_none_or(|group| {
                slots.get(group).copied().unwrap_or(0) < self.group_limits[group]
            })
            && job
                .submission
                .parents
                .iter()
                .all(|parent| matches!(self.jobs[parent].phase, Phase::Succeeded(_)))
    }

    pub fn next_claimable(&self, at_ms: u64) -> Option<(&String, &Job)> {
        let slots = self.occupancy(at_ms);
        self.jobs
            .iter()
            .find(|(_, job)| self.claimable(job, at_ms, &slots))
    }

    pub fn validate(&self, event: &Event) -> Result<()> {
        match event {
            Event::Submitted { job_id, submission } => {
                if *job_id != self.next_id() || self.keys.contains_key(&submission.idempotency_key)
                {
                    return Err(Error(409, "submission already exists"));
                }
                match (&submission.group, submission.group_limit) {
                    (None, None) => (),
                    (Some(group), Some(limit)) if limit > 0 => {
                        if self
                            .group_limits
                            .get(group)
                            .is_some_and(|&prior| prior != limit)
                        {
                            return Err(Error(409, "inconsistent group_limit"));
                        }
                    }
                    _ => {
                        return Err(Error(
                            400,
                            "group and positive group_limit must be provided together",
                        ));
                    }
                }
                if submission
                    .parents
                    .iter()
                    .any(|id| !self.jobs.contains_key(id))
                {
                    return Err(Error(400, "unknown parent"));
                }
            }
            Event::Claimed {
                job_id,
                at_ms,
                lease,
            } => {
                let job = self.job(job_id)?;
                if !self.claimable(job, *at_ms, &self.occupancy(*at_ms))
                    || job.last_fence.checked_add(1) != Some(lease.fencing_token)
                    || lease.deadline_ms <= *at_ms
                {
                    return Err(Error(409, "job cannot be claimed"));
                }
            }
            Event::Renewed {
                job_id,
                at_ms,
                lease,
            } => {
                let Phase::Leased(current) = &self.job(job_id)?.phase else {
                    return Err(NOT_AUTHORIZED);
                };
                if current.worker_id != lease.worker_id
                    || current.fencing_token != lease.fencing_token
                    || current.deadline_ms <= *at_ms
                    || lease.deadline_ms < current.deadline_ms
                {
                    return Err(NOT_AUTHORIZED);
                }
            }
            Event::Accepted {
                at_ms,
                worker_id,
                receipt,
            } => {
                let Phase::Leased(current) = &self.job(&receipt.job_id)?.phase else {
                    return Err(NOT_AUTHORIZED);
                };
                if current.worker_id != *worker_id || current.deadline_ms <= *at_ms {
                    return Err(NOT_AUTHORIZED);
                }
                // Fence the completion independently of worker identity and lease expiry.
                if current.fencing_token != receipt.fencing_token {
                    return Err(NOT_AUTHORIZED);
                }
            }
            Event::Published {
                job_id,
                fencing_token,
            } => {
                let Phase::Pending(accepted) = &self.job(job_id)?.phase else {
                    return Err(Error(409, "no pending completion"));
                };
                if accepted.receipt.fencing_token != *fencing_token {
                    return Err(Error(
                        409,
                        "receipt fence does not match pending completion",
                    ));
                }
            }
        }
        Ok(())
    }

    // Called only after validation, either on the durable write path or during replay.
    pub fn apply(&mut self, event: Event) {
        match event {
            Event::Submitted { job_id, submission } => {
                self.keys
                    .insert(submission.idempotency_key.clone(), job_id.clone());
                if let (Some(group), Some(limit)) = (&submission.group, submission.group_limit) {
                    self.group_limits.insert(group.clone(), limit);
                }
                self.jobs.insert(
                    job_id,
                    Job {
                        submission,
                        last_fence: 0,
                        phase: Phase::Queued,
                    },
                );
            }
            Event::Claimed { job_id, lease, .. } => {
                let job = self.jobs.get_mut(&job_id).unwrap();
                job.last_fence = lease.fencing_token;
                job.phase = Phase::Leased(lease);
            }
            Event::Renewed { job_id, lease, .. } => {
                self.jobs.get_mut(&job_id).unwrap().phase = Phase::Leased(lease);
            }
            Event::Accepted {
                worker_id, receipt, ..
            } => {
                let job = self.jobs.get_mut(&receipt.job_id).unwrap();
                job.phase = Phase::Pending(Accepted { worker_id, receipt });
            }
            Event::Published { job_id, .. } => {
                let job = self.jobs.get_mut(&job_id).unwrap();
                let Phase::Pending(accepted) = std::mem::replace(&mut job.phase, Phase::Queued)
                else {
                    unreachable!("publication must have been validated");
                };
                job.phase = Phase::Succeeded(accepted);
            }
        }
    }
}
