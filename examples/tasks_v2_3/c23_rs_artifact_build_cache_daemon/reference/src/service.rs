use crate::http::{self, Head, Remote, invalid, valid_key};
use crate::repo::{Blob, IngestError, Local, Record, Repo};
use std::collections::HashMap;
use std::io::{self, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::{Arc, mpsc};
use std::thread;
use std::time::{Duration, Instant};

struct Service {
    repo: Repo,
    remote: Remote,
}

enum Answer {
    Status(u16),
    Artifact(Record, Blob),
}

impl From<u16> for Answer {
    fn from(status: u16) -> Self {
        Self::Status(status)
    }
}

impl Service {
    fn put(&self, key: &str, head: &Head, reader: &mut BufReader<TcpStream>) -> io::Result<Answer> {
        let (Ok(digest), Ok(len)) = (head.digest(), head.length()) else {
            return Ok(400.into());
        };
        // Receive and validate before taking the key flight. An abandoned
        // client cannot block all other operations even on this same key.
        if let Some(expect) = head.field("expect") {
            if !expect.eq_ignore_ascii_case("100-continue") {
                return Ok(417.into());
            }
            reader
                .get_mut()
                .write_all(b"HTTP/1.1 100 Continue\r\n\r\n")?;
        }
        let mut stage = self.repo.stage()?;
        match stage.ingest(reader, len, digest) {
            Ok(()) => {}
            Err(IngestError::Mismatch) => return Ok(422.into()),
            Err(IngestError::Incomplete) => return Ok(400.into()),
            Err(IngestError::Disk(e)) => return Err(e),
        }
        let _flight = self.repo.key_flight(key)?;
        let previous = self.repo.read_record(key)?;
        if let Some(record) = &previous
            && !record.matches(digest, len)
        {
            return Ok(409.into());
        }
        let record = Record {
            digest: digest.to_owned(),
            len,
            pending: true,
            pinned: false,
        };
        self.repo.publish(key, &stage, &record)?;
        Ok(if previous.is_some() { 200 } else { 201 }.into())
    }

    fn local_get(&self, key: &str) -> io::Result<(Option<Answer>, Option<Record>, bool)> {
        let Some(record) = self.repo.read_record(key)? else {
            return Ok((None, None, false));
        };
        match self.repo.open_local(&record)? {
            Local::Valid(blob) => {
                self.repo.touch(&record.digest)?;
                Ok((Some(Answer::Artifact(record, blob)), None, false))
            }
            Local::Corrupt => Ok((None, Some(record), true)),
            Local::Absent => Ok((None, Some(record), false)),
        }
    }

    fn get(&self, key: &str) -> io::Result<Answer> {
        // Hits do not queue behind any remote operation for this key.
        if let Some(hit) = self.local_get(key)?.0 {
            return Ok(hit);
        }
        let _flight = self.repo.key_flight(key)?;
        let (hit, known, corrupt) = self.local_get(key)?;
        if let Some(hit) = hit {
            return Ok(hit);
        }
        let mut reply = match self.remote.request("GET", key, None) {
            Ok(reply) => reply,
            Err(_) => return Ok(if corrupt { 502 } else { 503 }.into()),
        };
        match reply.status {
            404 => return Ok(if corrupt { 502 } else { 404 }.into()),
            503 => return Ok(503.into()),
            200 => {}
            _ => return Ok(502.into()),
        }
        let (Ok(digest), Ok(len)) = (reply.head.digest(), reply.head.length()) else {
            return Ok(502.into());
        };
        if known
            .as_ref()
            .is_some_and(|record| !record.matches(digest, len))
        {
            return Ok(502.into());
        }
        let mut stage = self.repo.stage()?;
        match stage.ingest(&mut reply.body, len, digest) {
            Ok(()) => {}
            Err(IngestError::Incomplete | IngestError::Mismatch) => return Ok(502.into()),
            Err(IngestError::Disk(e)) => return Err(e),
        }
        let record = Record {
            digest: digest.to_owned(),
            len,
            pending: false,
            pinned: false,
        };
        let blob = self.repo.publish(key, &stage, &record)?;
        Ok(Answer::Artifact(record, blob))
    }

    fn dispatch(&self, head: &Head, reader: &mut BufReader<TcpStream>) -> io::Result<Answer> {
        let Ok((method, path)) = head.request() else {
            return Ok(400.into());
        };
        if path == "/health" {
            return Ok(if matches!(method, "GET" | "HEAD") {
                200
            } else {
                405
            }
            .into());
        }
        if let Some(key) = path.strip_prefix("/cache/") {
            if !valid_key(key) {
                return Ok(400.into());
            }
            return match method {
                "GET" | "HEAD" => self.get(key),
                "PUT" => self.put(key, head, reader),
                _ => Ok(405.into()),
            };
        }
        if let Some(key) = path.strip_prefix("/pins/") {
            if !valid_key(key) {
                return Ok(400.into());
            }
            return match method {
                "PUT" | "DELETE" => Ok(if self.repo.set_pin(key, method == "PUT")? {
                    200
                } else {
                    404
                }
                .into()),
                _ => Ok(405.into()),
            };
        }
        Ok(404.into())
    }

    fn connection(&self, stream: TcpStream) -> io::Result<()> {
        stream.set_read_timeout(Some(Duration::from_secs(30)))?;
        stream.set_write_timeout(Some(Duration::from_secs(30)))?;
        let mut reader = BufReader::new(stream);
        let head = match Head::read(&mut reader) {
            Ok(head) => head,
            Err(_) => return http::response(reader.get_mut(), 400, None, 0),
        };
        let head_only = matches!(head.request(), Ok(("HEAD", _)));
        let answer = match self.dispatch(&head, &mut reader) {
            Ok(answer) => answer,
            Err(e) => {
                eprintln!("cache operation: {e}");
                500.into()
            }
        };
        let stream = reader.get_mut();
        match answer {
            Answer::Status(status) => http::response(stream, status, None, 0),
            Answer::Artifact(record, mut blob) => {
                http::response(stream, 200, Some(&record.digest), record.len)?;
                if !head_only
                    && io::copy(&mut (&mut blob.file).take(record.len), stream)? != record.len
                {
                    return Err(invalid("validated object was truncated while serving"));
                }
                // Blob's shared use lease stays live until after the last
                // byte sent (or until a failed/closed client socket unwinds).
                Ok(())
            }
        }
    }

    fn push(&self, key: &str) -> io::Result<bool> {
        let Some(_flight) = self.repo.try_push_flight(key)? else {
            return Ok(false);
        };
        let Some(record) = self.repo.read_record(key)?.filter(|record| record.pending) else {
            return Ok(true);
        };
        // A crashed or timed-out worker could already have committed remotely.
        // Only a definite absence permits a new PUT; never trust an ambiguous
        // error as an absent receipt.
        let probe = self.remote.request("HEAD", key, None)?;
        match probe.status {
            200 => {
                if record.matches(probe.head.digest()?, probe.head.length()?) {
                    self.repo.acknowledge(key, &record)?;
                    return Ok(true);
                }
                return Ok(false);
            }
            404 => {}
            _ => return Ok(false),
        }
        drop(probe);
        let Local::Valid(mut blob) = self.repo.open_local(&record)? else {
            return Ok(false);
        };
        let receipt = self.remote.request(
            "PUT",
            key,
            Some((&record.digest, record.len, &mut blob.file)),
        )?;
        if (200..300).contains(&receipt.status) {
            self.repo.acknowledge(key, &record)?;
            Ok(true)
        } else {
            Ok(false)
        }
    }
}

fn run_pushes(service: Arc<Service>) {
    const PARALLEL: usize = 32;
    let (tx, rx) = mpsc::channel::<(String, bool)>();
    // None means running; Some is the earliest next attempt. This map is
    // only scheduling state. The pending flag in the repository is the queue.
    let mut jobs: HashMap<String, (u32, Option<Instant>)> = HashMap::new();
    let mut active = 0;
    loop {
        while let Ok((key, done)) = rx.try_recv() {
            active -= 1;
            if done {
                jobs.remove(&key);
            } else if let Some((failures, until)) = jobs.get_mut(&key) {
                let delay = 100 * (1 << (*failures).min(4));
                *failures = failures.saturating_add(1);
                *until = Some(Instant::now() + Duration::from_millis(delay));
            }
        }
        if active < PARALLEL
            && let Ok(keys) = service.repo.key_names()
        {
            // Oldest overdue jobs first so a backlog doesn't starve keys
            // behind a full group of repeatedly failing uploads.
            let now = Instant::now();
            let mut ripe = Vec::new();
            for key in keys {
                if !service
                    .repo
                    .read_record(&key)
                    .ok()
                    .flatten()
                    .is_some_and(|r| r.pending)
                {
                    if matches!(jobs.get(&key), Some((_, Some(_)))) {
                        jobs.remove(&key);
                    }
                    continue;
                }
                match jobs.get(&key) {
                    Some((_, Some(when))) if *when <= now => ripe.push((*when, key)),
                    None => {
                        jobs.insert(key.clone(), (0, Some(now)));
                        ripe.push((now, key));
                    }
                    _ => {}
                }
            }
            ripe.sort_unstable();
            for (_, key) in ripe.into_iter().take(PARALLEL - active) {
                let old = jobs.insert(key.clone(), (0, None));
                if let Some((failures, _)) = old {
                    jobs.get_mut(&key).unwrap().0 = failures;
                }
                let task = (service.clone(), tx.clone(), key.clone());
                let result = thread::Builder::new()
                    .name("remote-upload".into())
                    .spawn(move || {
                        let (service, tx, key) = task;
                        let done = service.push(&key).unwrap_or(false);
                        let _ = tx.send((key, done));
                    });
                if result.is_ok() {
                    active += 1;
                } else {
                    jobs.remove(&key);
                }
            }
        }
        thread::sleep(Duration::from_millis(60));
    }
}

pub fn serve(repo: Repo, listen: &str, remote: &str) -> io::Result<()> {
    repo.initialize()?;
    let remote = Remote::parse(remote)?;
    let listener = TcpListener::bind(listen)?;
    let addr = listener.local_addr()?;
    let service = Arc::new(Service { repo, remote });
    let scheduler = service.clone();
    thread::Builder::new()
        .name("upload-queue".into())
        .spawn(move || run_pushes(scheduler))?;
    {
        let mut stdout = io::stdout().lock();
        writeln!(stdout, "LISTEN {addr}")?;
        stdout.flush()?;
    }
    for stream in listener.incoming() {
        let stream = match stream {
            Ok(stream) => stream,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        };
        let service = service.clone();
        if let Err(e) = thread::Builder::new()
            .name("cache-client".into())
            .spawn(move || {
                let _ = service.connection(stream);
            })
        {
            eprintln!("could not start HTTP handler: {e}");
        }
    }
    Ok(())
}
