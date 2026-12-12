use crate::http::{self, Reply, Request};
use crate::storage::Journal;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::io;
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
struct Submission {
    idempotency_key: String,
    #[serde(default)]
    parents: Vec<String>,
    group: Option<String>,
    group_limit: Option<usize>,
    #[serde(default)]
    payload: Value,
}

#[derive(Deserialize)]
struct Claim {
    worker_id: String,
    lease_ms: u64,
}

#[derive(Deserialize)]
struct Heartbeat {
    worker_id: String,
    fencing_token: u64,
    lease_ms: u64,
}

#[derive(Deserialize)]
struct Completion {
    worker_id: String,
    fencing_token: u64,
    output: Value,
}

#[derive(Clone, Deserialize, Serialize)]
struct Lease {
    worker_id: String,
    expires_ms: u64,
}

#[derive(Clone, Deserialize, Serialize)]
struct Job {
    input: Submission,
    fencing_token: u64,
    lease: Option<Lease>,
    output: Option<Value>,
}

#[derive(Clone, Default, Deserialize, Serialize)]
pub struct Queue {
    jobs: BTreeMap<String, Job>,
}

pub struct Scheduler {
    state: Queue,
    journal: Journal,
    sink: String,
}

impl Scheduler {
    pub fn open(dir: &Path, sink: &str) -> io::Result<Self> {
        let (journal, state) = Journal::open(dir)?;
        Ok(Self {
            state,
            journal,
            sink: sink.to_owned(),
        })
    }

    pub fn handle(&mut self, request: Request) -> Reply {
        let parts: Vec<_> = request.path.trim_start_matches('/').split('/').collect();
        match (request.method.as_str(), parts.as_slice()) {
            ("GET", ["health"]) => (200, json!({"ready": true})),
            ("POST", ["jobs"]) => decode(request.body, |input| self.submit(input)),
            ("POST", ["claim"]) => decode(request.body, |claim| self.claim(claim)),
            ("GET", ["jobs", id]) => self.inspect(id),
            ("POST", ["jobs", id, "heartbeat"]) => {
                decode(request.body, |beat| self.heartbeat(id, beat))
            }
            ("POST", ["jobs", id, "complete"]) => {
                decode(request.body, |done| self.complete(id, done))
            }
            _ => (404, json!({"error": "not found"})),
        }
    }

    fn save(&mut self, next: Queue, body: Value) -> Reply {
        match self.journal.record(&next) {
            Ok(()) => {
                self.state = next;
                (200, body)
            }
            Err(_) => (503, json!({"error": "could not save queue"})),
        }
    }

    fn submit(&mut self, input: Submission) -> Reply {
        if let Some((id, job)) = self
            .state
            .jobs
            .iter()
            .find(|(_, j)| j.input.idempotency_key == input.idempotency_key)
        {
            return if job.input == input {
                (200, json!({"job_id": id}))
            } else {
                conflict()
            };
        }
        if input
            .parents
            .iter()
            .any(|id| !self.state.jobs.contains_key(id))
        {
            return conflict();
        }
        let mut next = self.state.clone();
        let id = format!("job-{}", next.jobs.len() + 1);
        next.jobs.insert(
            id.clone(),
            Job {
                input,
                fencing_token: 0,
                lease: None,
                output: None,
            },
        );
        self.save(next, json!({"job_id": id}))
    }

    fn claim(&mut self, claim: Claim) -> Reply {
        let now = now_ms();
        let Some((id, _)) = self.state.jobs.iter().find(|(_, job)| {
            job.output.is_none()
                && job.lease.as_ref().is_none_or(|l| l.expires_ms <= now)
                && job
                    .input
                    .parents
                    .first()
                    .is_none_or(|parent| self.state.jobs[parent].output.is_some())
        }) else {
            return (200, Value::Null);
        };
        let mut next = self.state.clone();
        let job = next.jobs.get_mut(id).unwrap();
        job.fencing_token += 1;
        job.lease = Some(Lease {
            worker_id: claim.worker_id,
            expires_ms: now.saturating_add(claim.lease_ms),
        });
        let reply = json!({"job_id": id, "fencing_token": job.fencing_token, "lease_ms": claim.lease_ms, "payload": job.input.payload});
        self.save(next, reply)
    }

    fn heartbeat(&mut self, id: &str, beat: Heartbeat) -> Reply {
        let mut next = self.state.clone();
        let Some(job) = next.jobs.get_mut(id) else {
            return conflict();
        };
        let Some(lease) = job.lease.as_mut() else {
            return conflict();
        };
        let now = now_ms();
        if job.fencing_token != beat.fencing_token
            || lease.worker_id != beat.worker_id
            || lease.expires_ms <= now
        {
            return conflict();
        }
        lease.expires_ms = now.saturating_add(beat.lease_ms);
        self.save(next, json!({"renewed": true}))
    }

    fn complete(&mut self, id: &str, done: Completion) -> Reply {
        let mut next = self.state.clone();
        let Some(job) = next.jobs.get_mut(id) else {
            return conflict();
        };
        if job.output.is_some()
            || job
                .lease
                .as_ref()
                .is_none_or(|l| l.worker_id != done.worker_id)
        {
            return conflict();
        }
        let artifact =
            json!({"job_id": id, "fencing_token": done.fencing_token, "output": done.output});
        if !http::publish(&self.sink, &artifact).unwrap_or(false) {
            return (503, json!({"error": "publish unavailable"}));
        }
        job.output = Some(done.output);
        job.lease = None;
        self.save(next, json!({"published": true}))
    }

    fn inspect(&self, id: &str) -> Reply {
        match self.state.jobs.get(id) {
            Some(job) => {
                let state = if job.output.is_some() {
                    "succeeded"
                } else if job.lease.as_ref().is_some_and(|l| l.expires_ms > now_ms()) {
                    "running"
                } else {
                    "queued"
                };
                (200, json!({"state": state}))
            }
            None => (404, json!({"error": "not found"})),
        }
    }
}

fn decode<T: serde::de::DeserializeOwned>(body: Value, f: impl FnOnce(T) -> Reply) -> Reply {
    match serde_json::from_value(body) {
        Ok(value) => f(value),
        Err(_) => (400, json!({"error": "invalid JSON fields"})),
    }
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

fn conflict() -> Reply {
    (409, json!({"error": "job is unavailable for this request"}))
}
