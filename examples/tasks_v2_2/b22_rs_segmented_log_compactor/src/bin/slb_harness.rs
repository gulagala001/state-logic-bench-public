//! Private grader bridge. The candidate owns policy; this file owns simulated storage.
use std::cell::RefCell;
use std::collections::{BTreeMap, HashMap};
use std::io::{self, BufRead, BufWriter, Write};

use slb_candidate::Compactor;
use slb_candidate::contract::{Event, Record, Reply, Segment, World};

struct Log {
    head: Segment,
    last_segment: Segment,
    last_version: u64,
    segments: BTreeMap<Segment, Vec<Record>>,
}

impl Log {
    fn new() -> Self {
        Self {
            head: 1,
            last_segment: 1,
            last_version: 0,
            segments: BTreeMap::from([(1, Vec::new())]),
        }
    }

    fn allocate_segment(&mut self, records: Vec<Record>) -> Option<Segment> {
        let id = self.last_segment.checked_add(1)?;
        self.segments.insert(id, records);
        self.last_segment = id;
        Some(id)
    }
}

struct StepWorld<'a> {
    log: &'a mut Log,
    expected_append: Option<(&'a str, Option<&'a str>)>,
    appends: usize,
    removed: Vec<Segment>,
    violations: RefCell<Vec<String>>,
}

impl<'a> StepWorld<'a> {
    fn new(log: &'a mut Log, event: Option<&'a Event>) -> Self {
        // Do not filter replays: the judge needs to see any effects they cause.
        let expected_append = match event {
            Some(Event::Put { key, value }) => Some((key.as_str(), Some(value.as_str()))),
            Some(Event::Delete { key }) => Some((key.as_str(), None)),
            _ => None,
        };
        Self {
            log,
            expected_append,
            appends: 0,
            removed: Vec::new(),
            violations: RefCell::new(Vec::new()),
        }
    }

    fn reject(&self, message: impl Into<String>) {
        self.violations.borrow_mut().push(message.into());
    }
}

impl World for StepWorld<'_> {
    fn head(&self) -> Segment {
        self.log.head
    }

    fn segments(&self) -> Vec<Segment> {
        self.log.segments.keys().copied().collect()
    }

    fn records(&self, segment: Segment) -> Vec<Record> {
        match self.log.segments.get(&segment) {
            Some(records) => records.clone(),
            None => {
                self.reject(format!("records: segment {segment} is not resident"));
                Vec::new()
            }
        }
    }

    fn append(&mut self, key: &str, value: Option<&str>) {
        if self.expected_append != Some((key, value)) {
            self.reject("append: record does not match the current Put or Delete");
            return;
        }
        if self.appends != 0 {
            self.reject("append: multiple appends for one event");
            return;
        }
        let Some(version) = self.log.last_version.checked_add(1) else {
            self.reject("append: version space exhausted");
            return;
        };
        let Some(head) = self.log.segments.get_mut(&self.log.head) else {
            self.reject("append: head is not resident");
            return;
        };
        head.push(Record {
            version,
            key: key.to_owned(),
            value: value.map(str::to_owned),
        });
        self.log.last_version = version;
        self.appends += 1;
    }

    fn rotate(&mut self) {
        let Some(head) = self.log.segments.get(&self.log.head) else {
            self.reject("rotate: head is not resident");
            return;
        };
        if head.is_empty() {
            return;
        }
        match self.log.allocate_segment(Vec::new()) {
            Some(id) => self.log.head = id,
            None => self.reject("rotate: segment ID space exhausted"),
        }
    }

    fn create(&mut self, records: &[Record]) -> Segment {
        // Zero is never a resident ID; rejected calls allocate no segment.
        if records.is_empty() {
            self.reject("create: empty sealed segment");
            return 0;
        }
        let resident: HashMap<_, _> = self
            .log
            .segments
            .values()
            .flatten()
            .map(|record| (record.version, record))
            .collect();
        for record in records {
            if resident.get(&record.version) != Some(&record) {
                self.reject(format!(
                    "create: version {} is not an exact resident record",
                    record.version
                ));
                return 0;
            }
        }
        match self.log.allocate_segment(records.to_vec()) {
            Some(id) => id,
            None => {
                self.reject("create: segment ID space exhausted");
                0
            }
        }
    }

    fn remove(&mut self, segment: Segment) {
        // The judge, not the world, tracks reader pins. Report every actual removal.
        if segment == self.log.head {
            self.reject("remove: cannot remove the active head");
        } else if self.log.segments.remove(&segment).is_none() {
            self.reject(format!("remove: segment {segment} is not resident"));
        } else {
            self.removed.push(segment);
        }
    }
}

enum Command {
    Init(u64),
    Step(u64, Event),
}

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn number(token: &str) -> io::Result<u64> {
    if !token.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err(invalid("expected a decimal u64"));
    }
    token.parse().map_err(|_| invalid("expected a decimal u64"))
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
    if !pairs.remainder().is_empty() {
        return Err(invalid("hex token must have an even length"));
    }
    let bytes = pairs
        .map(|pair| Ok((digit(pair[0])? << 4) | digit(pair[1])?))
        .collect::<io::Result<Vec<_>>>()?;
    String::from_utf8(bytes).map_err(|_| invalid("decoded hex is not UTF-8"))
}

fn parse(line: &str) -> io::Result<Command> {
    // The only admitted JSON value is an unescaped ASCII command string.
    let command = line
        .trim_ascii()
        .strip_prefix('{')
        .and_then(|line| line.strip_suffix('}'))
        .and_then(|line| line.trim_ascii().strip_prefix("\"cmd\""))
        .and_then(|line| line.trim_ascii_start().strip_prefix(':'))
        .and_then(|line| line.trim_ascii().strip_prefix('"'))
        .and_then(|line| line.strip_suffix('"'))
        .filter(|cmd| {
            cmd.bytes()
                .all(|byte| matches!(byte, b' '..=b'~') && byte != b'"' && byte != b'\\')
        })
        .ok_or_else(|| invalid("expected a JSON object with a single ASCII cmd string"))?;
    let tokens: Vec<_> = command.split_ascii_whitespace().collect();
    match tokens.as_slice() {
        ["init", lease] => Ok(Command::Init(number(lease)?)),
        [id, args @ ..] => {
            let id = number(id)?;
            let event = match args {
                ["put", key, value] => Event::Put {
                    key: unhex(key)?,
                    value: unhex(value)?,
                },
                ["delete", key] => Event::Delete { key: unhex(key)? },
                ["open_reader", reader] => Event::OpenReader {
                    reader: number(reader)?,
                },
                ["read_key", reader, key] => Event::ReadKey {
                    reader: number(reader)?,
                    key: unhex(key)?,
                },
                ["close_reader", reader] => Event::CloseReader {
                    reader: number(reader)?,
                },
                ["rotate"] => Event::Rotate,
                ["compact_tick"] => Event::CompactTick,
                ["clock", now] => Event::Clock { now: number(now)? },
                _ => return Err(invalid("unknown command or wrong number of arguments")),
            };
            Ok(Command::Step(id, event))
        }
        [] => Err(invalid("empty command")),
    }
}

fn write_hex(out: &mut impl Write, value: Option<&str>) -> io::Result<()> {
    match value {
        None => out.write_all(b"null"),
        Some("") => out.write_all(b"\"-\""),
        Some(value) => {
            const HEX: &[u8; 16] = b"0123456789abcdef";
            out.write_all(b"\"")?;
            for byte in value.bytes() {
                out.write_all(&[HEX[(byte >> 4) as usize], HEX[(byte & 15) as usize]])?;
            }
            out.write_all(b"\"")
        }
    }
}

fn write_ids(out: &mut impl Write, ids: &[Segment]) -> io::Result<()> {
    out.write_all(b"[")?;
    for (i, id) in ids.iter().enumerate() {
        if i != 0 {
            out.write_all(b",")?;
        }
        write!(out, "{id}")?;
    }
    out.write_all(b"]")
}

fn respond(out: &mut impl Write, reply: &Reply, world: &StepWorld<'_>) -> io::Result<()> {
    out.write_all(b"{\"reply\":")?;
    match reply {
        Reply::Idle => out.write_all(b"[\"idle\"]")?,
        Reply::Gone => out.write_all(b"[\"gone\"]")?,
        Reply::Opened(ids) => {
            out.write_all(b"[\"opened\",")?;
            write_ids(out, ids)?;
            out.write_all(b"]")?;
        }
        Reply::Value(value) => {
            out.write_all(b"[\"value\",")?;
            write_hex(out, value.as_deref())?;
            out.write_all(b"]")?;
        }
    }
    write!(out, ",\"head\":{},\"segments\":[", world.log.head)?;
    for (i, (id, records)) in world.log.segments.iter().enumerate() {
        if i != 0 {
            out.write_all(b",")?;
        }
        write!(out, "[{id},[")?;
        for (j, record) in records.iter().enumerate() {
            if j != 0 {
                out.write_all(b",")?;
            }
            write!(out, "[{},", record.version)?;
            write_hex(out, Some(&record.key))?;
            out.write_all(b",")?;
            write_hex(out, record.value.as_deref())?;
            out.write_all(b"]")?;
        }
        out.write_all(b"]]")?;
    }
    write!(out, "],\"appends\":{},\"removed\":", world.appends)?;
    write_ids(out, &world.removed)?;
    out.write_all(b",\"violations\":[")?;
    for (i, violation) in world.violations.borrow().iter().enumerate() {
        if i != 0 {
            out.write_all(b",")?;
        }
        // Violations contain only fixed ASCII prose and decimal IDs, never input text.
        write!(out, "\"{violation}\"")?;
    }
    out.write_all(b"]}\n")?;
    out.flush()
}

fn main() -> io::Result<()> {
    let mut lines = io::stdin().lock().lines();
    let mut out = BufWriter::new(io::stdout().lock());
    let line = lines
        .next()
        .transpose()?
        .ok_or_else(|| invalid("expected init"))?;
    let Command::Init(lease_ticks) = parse(&line)? else {
        return Err(invalid("first command must be init"));
    };
    let mut candidate = Compactor::new(lease_ticks);
    let mut log = Log::new();
    respond(&mut out, &Reply::Idle, &StepWorld::new(&mut log, None))?;
    for line in lines {
        let Command::Step(id, event) = parse(&line?)? else {
            return Err(invalid("init is only allowed once"));
        };
        let mut world = StepWorld::new(&mut log, Some(&event));
        let reply = candidate.step(id, event.clone(), &mut world);
        respond(&mut out, &reply, &world)?;
    }
    Ok(())
}
