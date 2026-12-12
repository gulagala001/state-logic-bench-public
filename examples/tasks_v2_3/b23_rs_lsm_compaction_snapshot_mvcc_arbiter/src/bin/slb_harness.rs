//! Private grader bridge: physical storage and worker delivery, not arbiter policy.
use std::collections::{BTreeMap, BTreeSet};
use std::io::{self, BufRead, BufWriter, Write};

use slb_candidate::Arbiter;
use slb_candidate::contract::{Config, Event, FileId, JobId, Record, Reply, Span, Table, World};

struct Work {
    inputs: Vec<FileId>,
    level: u32,
    span: Option<(String, String)>,
    // The selected records are copied at start, not read from current disk at delivery.
    records: Vec<Record>,
}

#[derive(Default)]
struct Disk {
    seq: u64,
    now: u64,
    last_file: FileId,
    last_job: JobId,
    files: BTreeMap<FileId, Table>,
    visible: BTreeSet<FileId>,
    jobs: BTreeMap<JobId, Work>,
    running: BTreeSet<JobId>,
}

impl Disk {
    fn store(&mut self, level: u32, records: Vec<Record>) -> Option<FileId> {
        let id = self.last_file.checked_add(1)?;
        self.files.insert(id, Table { id, level, records });
        self.last_file = id;
        Some(id)
    }

    fn finish(&mut self, job: JobId, materialize: bool, effects: &mut Effects) -> Option<FileId> {
        // Release before calling the candidate, even if the worker failed. Keep the
        // descriptor for later deliveries, including work that was previously stopped.
        self.running.remove(&job);
        let Some(work) = self.jobs.get(&job) else {
            effects.violations.push("finish: unknown job");
            return None;
        };
        if !materialize || work.records.is_empty() {
            return None;
        }
        let output = self.store(work.level, work.records.clone());
        if output.is_none() {
            effects.violations.push("finish: file ID space exhausted");
        }
        output
    }
}

struct Start {
    job: JobId,
    level: u32,
    inputs: Vec<FileId>,
    keep: Vec<u64>,
}

#[derive(Default)]
struct Effects {
    starts: Vec<Start>,
    cancels: Vec<JobId>,
    // Edits are attempts, including rejected calls, so the judge can attribute them.
    edits: Vec<(Vec<FileId>, Option<FileId>)>,
    unlinks: Vec<FileId>,
    receipt: Option<(JobId, Option<FileId>, bool)>,
    violations: Vec<&'static str>,
}

struct StepWorld<'a> {
    disk: &'a mut Disk,
    effects: &'a mut Effects,
    config: &'a Config,
    expected_flush: Option<(&'a str, Option<&'a str>)>,
    flushed: bool,
}

impl<'a> StepWorld<'a> {
    fn new(
        disk: &'a mut Disk,
        effects: &'a mut Effects,
        config: &'a Config,
        event: &'a Event,
    ) -> Self {
        let expected_flush = match event {
            Event::Write { key, value } => Some((key.as_str(), value.as_deref())),
            _ => None,
        };
        Self {
            disk,
            effects,
            config,
            expected_flush,
            flushed: false,
        }
    }

    fn reject(&mut self, message: &'static str) {
        self.effects.violations.push(message);
    }
}

impl World for StepWorld<'_> {
    fn manifest(&self) -> Vec<Table> {
        self.disk
            .visible
            .iter()
            .filter_map(|id| self.disk.files.get(id))
            .cloned()
            .collect()
    }

    fn sequence(&self) -> u64 {
        self.disk.seq
    }

    fn exists(&self, file: FileId) -> bool {
        self.disk.files.contains_key(&file)
    }

    fn flush(&mut self, key: &str, value: Option<&str>) {
        if self.expected_flush != Some((key, value)) {
            self.reject("flush: record does not match current write");
            return;
        }
        if self.flushed {
            self.reject("flush: multiple flushes for one write");
            return;
        }
        let Some(seq) = self.disk.seq.checked_add(1) else {
            self.reject("flush: sequence space exhausted");
            return;
        };
        let record = Record {
            seq,
            key: key.to_owned(),
            value: value.map(str::to_owned),
        };
        let Some(file) = self.disk.store(0, vec![record]) else {
            self.reject("flush: file ID space exhausted");
            return;
        };
        // Diagnose transient policy violations without hiding physical effects
        // from the independent judge.
        let l0_files = self
            .disk
            .visible
            .iter()
            .filter_map(|id| self.disk.files.get(id))
            .filter(|table| table.level == 0)
            .count();
        if l0_files >= self.config.l0_capacity {
            self.reject("flush: L0 capacity exceeded");
        }
        self.disk.visible.insert(file);
        self.disk.seq = seq;
        self.flushed = true;
    }

    fn start(&mut self, inputs: &[FileId], level: u32, keep: &[u64]) -> JobId {
        // A rejected start returns the non-job sentinel 0 and has no physical effect.
        if level == 0 {
            self.reject("start: output level must be positive");
            return 0;
        }
        if inputs.is_empty() {
            self.reject("start: no input files");
            return 0;
        }
        let wanted: BTreeSet<_> = keep.iter().copied().collect();
        if wanted.len() != keep.len() {
            self.reject("start: duplicate retained sequence");
            return 0;
        }
        let mut seen = BTreeSet::new();
        let mut found = BTreeSet::new();
        let mut bounds: Option<(&str, &str)> = None;
        let mut records = Vec::new();
        for id in inputs {
            if !seen.insert(*id) {
                self.reject("start: duplicate input file");
                return 0;
            }
            let Some(table) = self
                .disk
                .files
                .get(id)
                .filter(|_| self.disk.visible.contains(id))
            else {
                self.reject("start: input file is not visible");
                return 0;
            };
            for record in &table.records {
                // Include all input keys, not just the subset retained by the job.
                let key = record.key.as_str();
                bounds = Some(match bounds {
                    Some((first, last)) => (first.min(key), last.max(key)),
                    None => (key, key),
                });
                if wanted.contains(&record.seq) {
                    found.insert(record.seq);
                    records.push(record.clone());
                }
            }
        }
        if found != wanted {
            self.reject("start: retained sequence is not in the inputs");
            return 0;
        }
        let Some(job) = self.disk.last_job.checked_add(1) else {
            self.reject("start: job ID space exhausted");
            return 0;
        };
        let span = bounds.map(|(first, last)| (first.to_owned(), last.to_owned()));
        if self.disk.running.len() >= self.config.worker_slots {
            self.reject("start: worker capacity exceeded");
        }
        if let Some((first, last)) = &span {
            if self
                .disk
                .running
                .iter()
                .filter_map(|id| self.disk.jobs.get(id))
                .filter_map(|work| work.span.as_ref())
                .any(|(other_first, other_last)| first <= other_last && other_first <= last)
            {
                self.reject("start: overlapping active job span");
            }
        }
        self.disk.last_job = job;
        self.disk.jobs.insert(
            job,
            Work {
                inputs: inputs.to_vec(),
                level,
                span,
                records,
            },
        );
        self.disk.running.insert(job);
        self.effects.starts.push(Start {
            job,
            level,
            inputs: inputs.to_vec(),
            keep: keep.to_vec(),
        });
        job
    }

    fn cancel(&mut self, job: JobId) {
        if self.disk.running.remove(&job) {
            self.effects.cancels.push(job);
        } else {
            self.reject("cancel: job is not active");
        }
    }

    fn edit(&mut self, remove: &[FileId], add: Option<FileId>) {
        self.effects.edits.push((remove.to_vec(), add));
        let mut seen = BTreeSet::new();
        for id in remove {
            if !seen.insert(*id) {
                self.reject("edit: duplicate removal");
                return;
            }
            if !self.disk.visible.contains(id) || !self.disk.files.contains_key(id) {
                self.reject("edit: removal is not visible");
                return;
            }
        }
        if let Some(id) = add {
            if !self.disk.files.contains_key(&id) {
                self.reject("edit: addition is not resident");
                return;
            }
            if self.disk.visible.contains(&id) {
                self.reject("edit: addition is already visible");
                return;
            }
        }
        // Structural checks only: for example, add-only can be physically valid
        // while violating the judge's installation authorization for this event.
        for id in remove {
            self.disk.visible.remove(id);
        }
        if let Some(id) = add {
            self.disk.visible.insert(id);
        }
    }

    fn unlink(&mut self, file: FileId) {
        if self.disk.visible.contains(&file) {
            self.reject("unlink: file is visible");
        } else if self
            .disk
            .running
            .iter()
            .filter_map(|id| self.disk.jobs.get(id))
            .any(|work| work.inputs.contains(&file))
        {
            self.reject("unlink: file is an input to an active job");
        } else if self.disk.files.remove(&file).is_none() {
            self.reject("unlink: file is not resident");
        } else {
            self.effects.unlinks.push(file);
        }
    }
}

enum Command {
    Init(Config, Disk),
    Event(Event),
    Finish(JobId, bool, bool),
    Replay(JobId, Option<FileId>, bool),
}

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn number<T: std::str::FromStr>(token: &str) -> io::Result<T> {
    if token.is_empty() || !token.bytes().all(|b| b.is_ascii_digit()) {
        return Err(invalid("expected an unsigned decimal integer"));
    }
    token
        .parse()
        .map_err(|_| invalid("unsigned decimal integer out of range"))
}

fn flag(token: &str) -> io::Result<bool> {
    match token {
        "0" => Ok(false),
        "1" => Ok(true),
        _ => Err(invalid("expected a 0 or 1 flag")),
    }
}

fn optional_id(token: &str) -> io::Result<Option<u64>> {
    let id = number(token)?;
    Ok((id != 0).then_some(id))
}

fn unhex(token: &str) -> io::Result<String> {
    fn digit(byte: u8) -> io::Result<u8> {
        match byte {
            b'0'..=b'9' => Ok(byte - b'0'),
            b'a'..=b'f' => Ok(byte - b'a' + 10),
            b'A'..=b'F' => Ok(byte - b'A' + 10),
            _ => Err(invalid("invalid hex digit")),
        }
    }
    if token == "-" {
        return Ok(String::new());
    }
    let pairs = token.as_bytes().chunks_exact(2);
    if token.is_empty() || !pairs.remainder().is_empty() {
        return Err(invalid("hex token must be nonempty with even length"));
    }
    let bytes = pairs
        .map(|pair| Ok((digit(pair[0])? << 4) | digit(pair[1])?))
        .collect::<io::Result<Vec<_>>>()?;
    String::from_utf8(bytes).map_err(|_| invalid("decoded hex is not UTF-8"))
}

fn value(token: &str) -> io::Result<Option<String>> {
    if token == "~" {
        Ok(None)
    } else {
        unhex(token).map(Some)
    }
}

fn initial_disk(tables: &[&str]) -> io::Result<Disk> {
    let mut disk = Disk::default();
    for token in tables {
        let (level, body) = token
            .split_once(':')
            .ok_or_else(|| invalid("expected level and records"))?;
        let mut records = Vec::new();
        for entry in body.split(';') {
            let parts: Vec<_> = entry.split(',').collect();
            let [seq, key, val] = parts.as_slice() else {
                return Err(invalid("expected record sequence, key, and value"));
            };
            let seq = number(seq)?;
            records.push(Record {
                seq,
                key: unhex(key)?,
                value: value(val)?,
            });
            disk.seq = disk.seq.max(seq);
        }
        let id = disk
            .store(number(level)?, records)
            .ok_or_else(|| invalid("initial file ID space exhausted"))?;
        disk.visible.insert(id);
    }
    Ok(disk)
}

fn parse(line: &str) -> io::Result<Command> {
    // As in the Rust bridge template, only an unescaped ASCII command is admitted.
    let cmd = line
        .trim_ascii()
        .strip_prefix('{')
        .and_then(|s| s.strip_suffix('}'))
        .and_then(|s| s.trim_ascii().strip_prefix("\"cmd\""))
        .and_then(|s| s.trim_ascii_start().strip_prefix(':'))
        .and_then(|s| s.trim_ascii().strip_prefix('"'))
        .and_then(|s| s.strip_suffix('"'))
        .filter(|s| {
            s.bytes()
                .all(|b| matches!(b, b' '..=b'~') && b != b'"' && b != b'\\')
        })
        .ok_or_else(|| invalid("expected a JSON object with a single ASCII cmd string"))?;
    let tokens: Vec<_> = cmd.split_ascii_whitespace().collect();
    let event = match tokens.as_slice() {
        ["init", cap, slots, idle, tables @ ..] => {
            let config = Config {
                l0_capacity: number(cap)?,
                worker_slots: number(slots)?,
                snapshot_idle: number(idle)?,
            };
            return Ok(Command::Init(config, initial_disk(tables)?));
        }
        ["write", key, val] => Event::Write {
            key: unhex(key)?,
            value: value(val)?,
        },
        ["open", snapshot] => Event::Open {
            snapshot: number(snapshot)?,
        },
        ["read", snapshot, key] => Event::Read {
            snapshot: optional_id(snapshot)?,
            key: unhex(key)?,
        },
        ["renew", snapshot] => Event::Renew {
            snapshot: number(snapshot)?,
        },
        ["close", snapshot] => Event::Close {
            snapshot: number(snapshot)?,
        },
        ["maintain"] => Event::Maintain { urgent: None },
        ["maintain", first, last] => Event::Maintain {
            urgent: Some(Span {
                first: unhex(first)?,
                last: unhex(last)?,
            }),
        },
        ["cancel", job] => Event::Cancel { job: number(job)? },
        ["finish", job, ok, materialize] => {
            return Ok(Command::Finish(number(job)?, flag(ok)?, flag(materialize)?));
        }
        ["replay", job, output, ok] => {
            return Ok(Command::Replay(
                number(job)?,
                optional_id(output)?,
                flag(ok)?,
            ));
        }
        ["clock", now] => Event::Clock { now: number(now)? },
        _ => return Err(invalid("unknown command or wrong number of arguments")),
    };
    Ok(Command::Event(event))
}

fn write_hex(out: &mut impl Write, value: Option<&str>) -> io::Result<()> {
    match value {
        None => out.write_all(b"null"),
        Some("") => out.write_all(b"\"-\""),
        Some(s) => {
            const HEX: &[u8; 16] = b"0123456789abcdef";
            out.write_all(b"\"")?;
            for b in s.bytes() {
                out.write_all(&[HEX[(b >> 4) as usize], HEX[(b & 15) as usize]])?;
            }
            out.write_all(b"\"")
        }
    }
}

fn array<W: Write, I: IntoIterator>(
    out: &mut W,
    items: I,
    mut item: impl FnMut(&mut W, I::Item) -> io::Result<()>,
) -> io::Result<()> {
    out.write_all(b"[")?;
    for (i, entry) in items.into_iter().enumerate() {
        if i != 0 {
            out.write_all(b",")?;
        }
        item(out, entry)?;
    }
    out.write_all(b"]")
}

fn ids<'a>(out: &mut impl Write, values: impl IntoIterator<Item = &'a u64>) -> io::Result<()> {
    array(out, values, |out, id| write!(out, "{id}"))
}

fn nullable_id(out: &mut impl Write, id: Option<FileId>) -> io::Result<()> {
    match id {
        Some(id) => write!(out, "{id}"),
        None => out.write_all(b"null"),
    }
}

fn respond(out: &mut impl Write, reply: &Reply, disk: &Disk, effects: &Effects) -> io::Result<()> {
    out.write_all(b"{\"reply\":")?;
    match reply {
        Reply::Idle => out.write_all(b"[\"idle\"]")?,
        Reply::Written => out.write_all(b"[\"written\"]")?,
        Reply::Busy => out.write_all(b"[\"busy\"]")?,
        Reply::Opened => out.write_all(b"[\"opened\"]")?,
        Reply::Gone => out.write_all(b"[\"gone\"]")?,
        Reply::Value(value) => {
            out.write_all(b"[\"value\",")?;
            write_hex(out, value.as_deref())?;
            out.write_all(b"]")?;
        }
    }
    write!(out, ",\"seq\":{},\"now\":{},\"files\":", disk.seq, disk.now)?;
    array(out, disk.files.values(), |out, table| {
        write!(out, "[{},{},", table.id, table.level)?;
        array(out, &table.records, |out, record| {
            write!(out, "[{},", record.seq)?;
            write_hex(out, Some(&record.key))?;
            out.write_all(b",")?;
            write_hex(out, record.value.as_deref())?;
            out.write_all(b"]")
        })?;
        out.write_all(b"]")
    })?;
    out.write_all(b",\"manifest\":")?;
    ids(out, &disk.visible)?;
    out.write_all(b",\"running\":")?;
    ids(out, &disk.running)?;
    out.write_all(b",\"starts\":")?;
    array(out, &effects.starts, |out, start| {
        write!(out, "[{},{},", start.job, start.level)?;
        ids(out, &start.inputs)?;
        out.write_all(b",")?;
        ids(out, &start.keep)?;
        out.write_all(b"]")
    })?;
    out.write_all(b",\"cancels\":")?;
    ids(out, &effects.cancels)?;
    out.write_all(b",\"edits\":")?;
    array(out, &effects.edits, |out, (remove, add)| {
        out.write_all(b"[")?;
        ids(out, remove)?;
        out.write_all(b",")?;
        nullable_id(out, *add)?;
        out.write_all(b"]")
    })?;
    out.write_all(b",\"unlinks\":")?;
    ids(out, &effects.unlinks)?;
    out.write_all(b",\"receipt\":")?;
    if let Some((job, output, ok)) = effects.receipt {
        write!(out, "[{job},")?;
        nullable_id(out, output)?;
        write!(out, ",{ok}]")?;
    } else {
        out.write_all(b"null")?;
    }
    out.write_all(b",\"violations\":")?;
    array(out, &effects.violations, |out, message| {
        write!(out, "\"{message}\"")
    })?;
    out.write_all(b"}\n")?;
    out.flush()
}

fn main() -> io::Result<()> {
    let mut lines = io::stdin().lock().lines();
    let mut out = BufWriter::new(io::stdout().lock());
    let line = lines
        .next()
        .transpose()?
        .ok_or_else(|| invalid("expected init"))?;
    let Command::Init(config, mut disk) = parse(&line)? else {
        return Err(invalid("first command must be init"));
    };
    let mut candidate = Arbiter::new(config.clone());
    respond(&mut out, &Reply::Idle, &disk, &Effects::default())?;
    for line in lines {
        let mut effects = Effects::default();
        let event = match parse(&line?)? {
            Command::Init(..) => return Err(invalid("init is only allowed once")),
            Command::Event(Event::Clock { now }) => {
                if now < disk.now {
                    return Err(invalid("clock must be monotonic"));
                }
                disk.now = now;
                Event::Clock { now }
            }
            Command::Event(event) => event,
            Command::Finish(job, ok, materialize) => {
                let output = disk.finish(job, materialize, &mut effects);
                effects.receipt = Some((job, output, ok));
                Event::Finished { job, output, ok }
            }
            Command::Replay(job, output, ok) => {
                // Deliver unchanged, even for absent files or retired jobs; no host mutations.
                effects.receipt = Some((job, output, ok));
                Event::Finished { job, output, ok }
            }
        };
        let reply = candidate.step(
            event.clone(),
            &mut StepWorld::new(&mut disk, &mut effects, &config, &event),
        );
        respond(&mut out, &reply, &disk, &effects)?;
    }
    Ok(())
}
