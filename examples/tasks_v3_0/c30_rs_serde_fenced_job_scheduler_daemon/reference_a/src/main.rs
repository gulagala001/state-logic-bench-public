mod http;
mod sink;
mod state;
mod wal;

use std::collections::HashMap;
use std::io::{self, BufReader};
use std::net::{Ipv4Addr, TcpListener, TcpStream};
use std::path::PathBuf;
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::thread;
use std::time::{Duration, Instant};

use serde::de::DeserializeOwned;
use serde_json::{Value, json};

use crate::http::{Request, TimedStream};
use crate::sink::Sink;
use crate::state::{
    Claim, Completion, Error, Event, Grant, Heartbeat, Lease, Phase, Receipt, Result, Submission,
    deadline, now_ms,
};
use crate::wal::Store;

const RETRY_DELAY: Duration = Duration::from_millis(180);

// Only this in-memory dispatch schedule is disposable. The corresponding Pending
// state and its exact receipt tuple have already been made durable in the WAL.
enum Dispatch {
    InFlight,
    Due(Instant),
}

struct Runtime {
    store: Store,
    dispatch: HashMap<String, Dispatch>,
}

struct Scheduler {
    runtime: Mutex<Runtime>,
    work_changed: Condvar,
    sink: Sink,
}

impl Scheduler {
    fn new(store: Store, sink: Sink) -> Self {
        let now = Instant::now();
        let dispatch = store
            .state
            .jobs
            .iter()
            .filter(|(_, job)| matches!(job.phase, Phase::Pending(_)))
            .map(|(job_id, _)| (job_id.clone(), Dispatch::Due(now)))
            .collect();
        Self {
            runtime: Mutex::new(Runtime { store, dispatch }),
            work_changed: Condvar::new(),
            sink,
        }
    }

    fn lock(&self) -> MutexGuard<'_, Runtime> {
        self.runtime.lock().unwrap()
    }

    fn run_retry_worker(&self) {
        loop {
            let mut runtime = self.lock();
            let receipt = loop {
                if runtime.store.ready().is_err() {
                    return;
                }
                let next = runtime
                    .dispatch
                    .iter()
                    .filter_map(|(id, dispatch)| match dispatch {
                        Dispatch::InFlight => None,
                        Dispatch::Due(when) => Some((*when, id)),
                    })
                    .min();
                let Some((when, id)) = next else {
                    runtime = self.work_changed.wait(runtime).unwrap();
                    continue;
                };
                let sleep = when.saturating_duration_since(Instant::now());
                if !sleep.is_zero() {
                    runtime = self.work_changed.wait_timeout(runtime, sleep).unwrap().0;
                    continue;
                }
                let Phase::Pending(pending) = &runtime.store.state.jobs[id].phase else {
                    unreachable!("only pending jobs can be dispatched");
                };
                let receipt = pending.receipt.clone();
                runtime
                    .dispatch
                    .insert(receipt.job_id.clone(), Dispatch::InFlight);
                break receipt;
            };
            drop(runtime);
            self.dispatch(receipt);
        }
    }

    fn dispatch(&self, receipt: Receipt) {
        // No state lock is held while determining what the external service did.
        let matched = self.sink.reconcile(&receipt);
        let mut runtime = self.lock();
        let Receipt {
            job_id,
            fencing_token,
            ..
        } = receipt;
        let published = matched
            && runtime
                .store
                .record(Event::Published {
                    job_id: job_id.clone(),
                    fencing_token,
                })
                .is_ok();
        if published {
            runtime.dispatch.remove(&job_id);
        } else {
            runtime
                .dispatch
                .insert(job_id, Dispatch::Due(Instant::now() + RETRY_DELAY));
        }
        self.work_changed.notify_one();
    }

    fn submit(&self, submission: Submission) -> Result<String> {
        let mut runtime = self.lock();
        let store = &mut runtime.store;
        store.ready()?;
        if let Some(id) = store.state.keys.get(&submission.idempotency_key) {
            return if store.state.jobs[id].submission == submission {
                Ok(id.clone())
            } else {
                Err(Error(
                    409,
                    "idempotency key was used for a different submission",
                ))
            };
        }
        let job_id = store.state.next_id();
        store.record(Event::Submitted {
            job_id: job_id.clone(),
            submission,
        })?;
        Ok(job_id)
    }

    fn claim(&self, request: Claim) -> Result<Option<Grant>> {
        let mut runtime = self.lock();
        let store = &mut runtime.store;
        store.ready()?;
        let at_ms = now_ms()?;
        let deadline_ms = deadline(at_ms, request.lease_ms)?;
        let Some((job_id, job)) = store.state.next_claimable(at_ms) else {
            return Ok(None);
        };
        let grant = Grant {
            job_id: job_id.clone(),
            fencing_token: job.last_fence + 1,
            lease_ms: request.lease_ms,
            payload: job.submission.payload.clone(),
        };
        store.record(Event::Claimed {
            job_id: grant.job_id.clone(),
            at_ms,
            lease: Lease {
                worker_id: request.worker_id,
                fencing_token: grant.fencing_token,
                deadline_ms,
            },
        })?;
        Ok(Some(grant))
    }

    fn heartbeat(&self, job_id: &str, request: Heartbeat) -> Result<()> {
        let mut runtime = self.lock();
        let at_ms = now_ms()?;
        let requested = deadline(at_ms, request.lease_ms)?;
        let Phase::Leased(current) = &runtime.store.state.job(job_id)?.phase else {
            return Err(Error(409, "lease is not current"));
        };
        // The requested lease duration is measured from now; don't shorten a
        // lease if it already covers that interval.
        let deadline_ms = requested.max(current.deadline_ms);
        runtime.store.record(Event::Renewed {
            job_id: job_id.to_owned(),
            at_ms,
            lease: Lease {
                worker_id: request.worker_id,
                fencing_token: request.fencing_token,
                deadline_ms,
            },
        })
    }

    fn complete(&self, job_id: &str, request: Completion) -> Result<()> {
        let mut runtime = self.lock();
        runtime.store.ready()?;
        let receipt = Receipt {
            job_id: job_id.to_owned(),
            fencing_token: request.fencing_token,
            output: request.output,
        };
        match &runtime.store.state.job(job_id)?.phase {
            Phase::Pending(accepted) | Phase::Succeeded(accepted) => {
                return if accepted.worker_id == request.worker_id && accepted.receipt == receipt {
                    Ok(())
                } else {
                    Err(Error(409, "a different completion was already accepted"))
                };
            }
            _ => (),
        }
        runtime.store.record(Event::Accepted {
            at_ms: now_ms()?,
            worker_id: request.worker_id,
            receipt: receipt.clone(),
        })?;
        // The initial reconciliation belongs to this request. A racing retry
        // can acknowledge the durable acceptance, but cannot dispatch again.
        runtime
            .dispatch
            .insert(job_id.to_owned(), Dispatch::InFlight);
        drop(runtime);
        self.dispatch(receipt);
        Ok(())
    }

    fn route(&self, request: Request) -> Result<(u16, Value)> {
        let method = request.method.as_str();
        let path = request.path.as_str();
        match (method, path) {
            ("GET", "/health") => {
                self.lock().store.ready()?;
                Ok((200, json!({"ready": true})))
            }
            ("POST", "/jobs") => {
                let id = self.submit(decode(&request.body)?)?;
                Ok((201, json!({"job_id": id})))
            }
            ("POST", "/claim") => {
                let grant = self.claim(decode(&request.body)?)?;
                Ok((200, json!(grant)))
            }
            _ => {
                let Some(rest) = path.strip_prefix("/jobs/") else {
                    return Err(Error(404, "no such endpoint"));
                };
                match (method, rest.split_once('/')) {
                    ("GET", None) => {
                        let runtime = self.lock();
                        let state = runtime.store.state.job(rest)?.phase.name();
                        Ok((200, json!({"state": state})))
                    }
                    ("POST", Some((id, "heartbeat"))) => {
                        self.heartbeat(id, decode(&request.body)?)?;
                        Ok((200, json!({"extended": true})))
                    }
                    ("POST", Some((id, "complete"))) => {
                        self.complete(id, decode(&request.body)?)?;
                        Ok((200, json!({"accepted": true})))
                    }
                    _ => Err(Error(404, "no such endpoint")),
                }
            }
        }
    }
}

fn decode<T: DeserializeOwned>(body: &[u8]) -> Result<T> {
    serde_json::from_slice(body).map_err(|_| Error(400, "invalid JSON body"))
}

fn handle(stream: TcpStream, scheduler: &Scheduler) -> io::Result<()> {
    let mut reader = BufReader::new(TimedStream::new(
        stream,
        Instant::now() + Duration::from_secs(4),
    ));
    let request = http::read_request(&mut reader);
    let stream = reader.into_inner().into_inner();
    let result = match request {
        Ok(request) => scheduler.route(request),
        Err(_) => Err(Error(400, "invalid HTTP request")),
    };
    let (status, body) = match result {
        Ok(response) => response,
        Err(Error(status, message)) => (status, json!({"error": message})),
    };
    let body = serde_json::to_vec(&body)?;
    let mut writer = TimedStream::new(stream, Instant::now() + Duration::from_secs(4));
    http::write_response(&mut writer, status, &body)
}

struct Args {
    port: u16,
    data_dir: PathBuf,
    sink_url: String,
}

fn parse_args() -> io::Result<Args> {
    let usage = || {
        io::Error::new(
            io::ErrorKind::InvalidInput,
            "usage: job-scheduler --port PORT --data-dir DIR --sink-url http://host:port",
        )
    };
    let mut args = std::env::args_os().skip(1);
    let mut port = None;
    let mut data_dir = None;
    let mut sink_url = None;
    while let Some(flag) = args.next() {
        let value = args.next().ok_or_else(usage)?;
        match flag.to_str() {
            Some("--port") if port.is_none() => {
                port = Some(
                    value
                        .to_str()
                        .and_then(|s| s.parse().ok())
                        .ok_or_else(usage)?,
                );
            }
            Some("--data-dir") if data_dir.is_none() => data_dir = Some(PathBuf::from(value)),
            Some("--sink-url") if sink_url.is_none() => {
                sink_url = Some(value.into_string().map_err(|_| usage())?)
            }
            _ => return Err(usage()),
        }
    }
    Ok(Args {
        port: port.ok_or_else(usage)?,
        data_dir: data_dir.ok_or_else(usage)?,
        sink_url: sink_url.ok_or_else(usage)?,
    })
}

fn run() -> io::Result<()> {
    let args = parse_args()?;
    let sink = Sink::new(&args.sink_url)?;
    let store = Store::open(&args.data_dir)?;
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, args.port))?;
    let scheduler = Arc::new(Scheduler::new(store, sink));
    let worker = Arc::clone(&scheduler);
    thread::Builder::new()
        .name("sink-retry".into())
        .spawn(move || worker.run_retry_worker())?;
    loop {
        let stream = match listener.accept() {
            Ok((stream, _)) => stream,
            Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
            Err(err) => return Err(err),
        };
        let app = Arc::clone(&scheduler);
        if let Err(err) = thread::Builder::new().spawn(move || {
            // Broken pipes are normal when a client leaves while a request is pending.
            let _ = handle(stream, &app);
        }) {
            eprintln!("could not serve HTTP connection: {err}");
        }
    }
}

fn main() {
    if let Err(err) = run() {
        eprintln!("job-scheduler: {err}");
        std::process::exit(1);
    }
}
