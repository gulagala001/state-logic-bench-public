//! Partition-local transactions. The lock file is stable; replaceable metadata
//! is never used as a lock. A transaction owns no TCP connection.
use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufReader, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};

use crate::Result;
use crate::codec::{MAGIC, Record, crc32, encode_frame, hex, read_frame};

const PROGRESS: &str = "progress";
const DISPATCH: &str = "dispatch";
const SCRATCH: &str = ".replace";
const META_MAGIC: [u8; 4] = *b"RWP1";
const META_BYTES: usize = 24;

pub struct Partition {
    path: PathBuf,
    segment_bytes: u64,
}

#[derive(Clone, Copy, Default)]
struct Progress {
    epoch: u64,
    confirmed: u64,
}

pub struct Disk<'a> {
    partition: &'a Partition,
    _lock: File,
    progress: Progress,
}

#[derive(Clone)]
pub struct Entry {
    pub record: Record,
    segment: u64,
    position: u64,
}

#[derive(Clone, Copy)]
struct Segment {
    start: u64,
    end: u64,
}

#[derive(Default)]
pub struct Log {
    pub entries: Vec<Entry>,
    ids: HashMap<String, u64>,
    tail: Option<Segment>,
}

impl Log {
    pub fn next(&self) -> u64 {
        self.entries.len() as u64
    }

    pub fn entry(&self, offset: u64) -> Option<&Entry> {
        usize::try_from(offset)
            .ok()
            .and_then(|index| self.entries.get(index))
    }
}

impl Partition {
    pub fn new(root: &Path, topic: &str, partition: u32, segment_bytes: u64) -> Self {
        // Hex preserves case distinctions on case-insensitive filesystems. Chunk
        // long topics to stay within component limits. `p-` cannot be hex.
        let mut path = root.join("topics");
        let key = hex(topic.as_bytes());
        for start in (0..key.len()).step_by(96) {
            path.push(&key[start..(start + 96).min(key.len())]);
        }
        path.push(format!("p-{partition}"));
        Self {
            path,
            segment_bytes,
        }
    }

    pub fn exists(&self) -> io::Result<bool> {
        self.path.try_exists()
    }

    pub fn lock(&self) -> Result<Disk<'_>> {
        ensure_dir(&self.path)?;
        let lock = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(self.path.join("lock"))?;
        lock.lock()?;
        let mut disk = Disk {
            partition: self,
            _lock: lock,
            progress: Progress::default(),
        };
        disk.progress = disk.load_progress()?;
        Ok(disk)
    }
}

impl Disk<'_> {
    fn path(&self, file: &str) -> PathBuf {
        self.partition.path.join(file)
    }

    fn segment_path(&self, start: u64) -> PathBuf {
        self.path(&format!("{start:020}.wal"))
    }

    pub fn sync_dir(&self) -> io::Result<()> {
        sync_directory(&self.partition.path)
    }

    fn load_progress(&self) -> Result<Progress> {
        let mut file = match File::open(self.path(PROGRESS)) {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                if self.path(DISPATCH).try_exists()? || !self.segments()?.is_empty() {
                    return Err("WAL corruption: missing partition progress metadata".into());
                }
                return Ok(Progress::default());
            }
            Err(e) => return Err(e.into()),
        };
        let mut bytes = [0; META_BYTES];
        if file.metadata()?.len() != META_BYTES as u64
            || file.read_exact(&mut bytes).is_err()
            || bytes[..4] != META_MAGIC
            || crc32(&bytes[..20]) != u32::from_le_bytes(bytes[20..].try_into().unwrap())
        {
            return Err("WAL corruption: invalid partition progress metadata".into());
        }
        let epoch = u64::from_le_bytes(bytes[4..12].try_into().unwrap());
        if epoch == 0 {
            return Err("WAL corruption: invalid persisted writer epoch".into());
        }
        Ok(Progress {
            epoch,
            confirmed: u64::from_le_bytes(bytes[12..20].try_into().unwrap()),
        })
    }

    fn replace(&self, name: &str, bytes: &[u8]) -> Result<()> {
        // One temporary name is safe under the stable lock. A killed writer can
        // leave the temp file behind; only the fsynced rename is authoritative.
        let temp = self.path(SCRATCH);
        let mut file = File::create(&temp)?;
        file.write_all(bytes)?;
        file.sync_all()?;
        fs::rename(temp, self.path(name))?;
        self.sync_dir()?;
        Ok(())
    }

    fn store_progress(&mut self, progress: Progress) -> Result<()> {
        let mut bytes = [0; META_BYTES];
        bytes[..4].copy_from_slice(&META_MAGIC);
        bytes[4..12].copy_from_slice(&progress.epoch.to_le_bytes());
        bytes[12..20].copy_from_slice(&progress.confirmed.to_le_bytes());
        let checksum = crc32(&bytes[..20]);
        bytes[20..].copy_from_slice(&checksum.to_le_bytes());
        self.replace(PROGRESS, &bytes)?;
        self.progress = progress;
        Ok(())
    }

    pub fn confirmed(&self) -> u64 {
        self.progress.confirmed
    }

    pub fn claim(&mut self, epoch: u64) -> Result<()> {
        if epoch < self.progress.epoch {
            return self.require_epoch(epoch);
        }
        if epoch > self.progress.epoch {
            self.store_progress(Progress {
                epoch,
                ..self.progress
            })?;
        } else {
            // A predecessor may have died between the rename and its dir fsync.
            self.sync_dir()?;
        }
        Ok(())
    }

    pub fn require_epoch(&self, epoch: u64) -> Result<()> {
        if epoch != self.progress.epoch {
            return Err(format!(
                "stale writer epoch {epoch}; local epoch is {}",
                self.progress.epoch
            )
            .into());
        }
        Ok(())
    }

    fn segments(&self) -> Result<Vec<u64>> {
        let mut segments = Vec::new();
        for entry in fs::read_dir(&self.partition.path)? {
            let entry = entry?;
            let name = entry.file_name();
            let Some(stem) = name.to_str().and_then(|name| name.strip_suffix(".wal")) else {
                continue;
            };
            let start = stem
                .parse::<u64>()
                .ok()
                .filter(|start| format!("{start:020}") == stem);
            if !entry.file_type()?.is_file() || start.is_none() {
                return Err(format!("WAL corruption: invalid segment {:?}", entry.path()).into());
            }
            segments.push(start.unwrap());
        }
        segments.sort_unstable();
        Ok(segments)
    }

    pub fn inspect(&self) -> Result<Log> {
        let segments = self.segments()?;
        let mut log = Log::default();
        for (index, &start) in segments.iter().enumerate() {
            if start != log.next() {
                return Err(
                    format!("WAL corruption: missing history before segment {start}").into(),
                );
            }
            let active = index + 1 == segments.len();
            let path = self.segment_path(start);
            let mut file = BufReader::new(File::open(&path)?);
            let mut end = file.get_ref().metadata()?.len();
            let mut position = 0;
            while position < end {
                let offset = log.next();
                match read_frame(&mut file, position, end)? {
                    Some(frame) => {
                        if frame.offset != offset || log.ids.contains_key(&frame.record.id) {
                            return Err(format!(
                                "WAL corruption: offset or duplicate ID at {offset}"
                            )
                            .into());
                        }
                        log.ids.insert(frame.record.id.clone(), offset);
                        log.entries.push(Entry {
                            record: frame.record,
                            segment: start,
                            position,
                        });
                        position += frame.size;
                    }
                    None => {
                        if !active
                            || offset < self.confirmed()
                            || has_later_frame(&mut file, position + 1, end, offset)?
                        {
                            return Err(format!(
                                "WAL corruption: damaged frame at offset {offset}"
                            )
                            .into());
                        }
                        // Truncating can never reuse an offset already sent with
                        // different bytes: the durable dispatch slot below is
                        // replayed before staging or exposing the repaired log.
                        self.repair_tail(&path, position)?;
                        end = position;
                    }
                }
            }
            if !active && end == 0 {
                return Err(format!("WAL corruption: empty sealed segment {start}").into());
            }
            log.tail = Some(Segment { start, end });
        }
        if log.next() < self.confirmed() {
            return Err(format!(
                "WAL corruption: confirmed history ends before offset {}",
                self.confirmed()
            )
            .into());
        }
        self.restore_dispatch(&mut log)?;
        Ok(log)
    }

    fn repair_tail(&self, path: &Path, position: u64) -> Result<()> {
        let writer = OpenOptions::new().write(true).open(path)?;
        writer.set_len(position)?;
        writer.sync_all()?;
        Ok(())
    }

    pub fn stage(&self, log: &mut Log, record: Record) -> Result<u64> {
        if let Some(&offset) = log.ids.get(&record.id) {
            let entry = log.entry(offset).unwrap();
            if record != entry.record {
                return Err(format!(
                    "ID {} already exists at offset {offset} with a different body",
                    record.id
                )
                .into());
            }
            self.ensure_durable(offset, entry)?;
            return Ok(offset);
        }
        self.append_frame(log, record)
    }

    fn append_frame(&self, log: &mut Log, record: Record) -> Result<u64> {
        let offset = log.next();
        let frame = encode_frame(offset, &record);
        let length = frame.len() as u64;
        let segment = log.tail.filter(|tail| {
            tail.end == 0 || tail.end.saturating_add(length) <= self.partition.segment_bytes
        });
        let (mut file, start, position) = match segment {
            None => (
                OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .open(self.segment_path(offset))?,
                offset,
                0,
            ),
            Some(tail) => (
                OpenOptions::new()
                    .append(true)
                    .open(self.segment_path(tail.start))?,
                tail.start,
                tail.end,
            ),
        };
        file.write_all(&frame)?;
        file.sync_all()?;
        self.sync_dir()?;
        log.ids.insert(record.id.clone(), offset);
        log.entries.push(Entry {
            record,
            segment: start,
            position,
        });
        log.tail = Some(Segment {
            start,
            end: position + length,
        });
        Ok(offset)
    }

    fn dispatch(&self) -> Result<Option<(u64, Record)>> {
        let mut file = match File::open(self.path(DISPATCH)) {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e.into()),
        };
        let end = file.metadata()?.len();
        let Some(frame) = read_frame(&mut file, 0, end)?.filter(|frame| frame.size == end) else {
            return Err("WAL corruption: invalid dispatch slot".into());
        };
        if frame.offset > self.confirmed() {
            return Err("WAL corruption: dispatch slot beyond the confirmed frontier".into());
        }
        Ok(Some((frame.offset, frame.record)))
    }

    fn restore_dispatch(&self, log: &mut Log) -> Result<()> {
        let Some((offset, record)) = self.dispatch()? else {
            return Ok(());
        };
        if let Some(entry) = log.entry(offset) {
            if entry.record != record {
                return Err(format!(
                    "WAL corruption: dispatch disagrees with local offset {offset}"
                )
                .into());
            }
        } else if log.next() == offset && !log.ids.contains_key(&record.id) {
            self.append_frame(log, record)?;
        } else {
            return Err(
                format!("WAL corruption: cannot recover dispatched offset {offset}").into(),
            );
        }
        Ok(())
    }

    fn check_entry(&self, offset: u64, entry: &Entry) -> Result<Option<File>> {
        let path = self.segment_path(entry.segment);
        let mut file = match OpenOptions::new().read(true).write(true).open(path) {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e.into()),
        };
        let end = file.metadata()?.len();
        match read_frame(&mut file, entry.position, end)? {
            Some(frame) if frame.offset == offset && frame.record == entry.record => Ok(Some(file)),
            _ => Ok(None),
        }
    }

    fn ensure_durable(&self, offset: u64, entry: &Entry) -> Result<()> {
        // Fast path: use the location from this invocation's checked snapshot.
        // A repaired last segment may have moved that frame. Re-scan only then.
        let file = if let Some(file) = self.check_entry(offset, entry)? {
            file
        } else {
            let log = self.inspect()?;
            let actual = log
                .entry(offset)
                .filter(|actual| actual.record == entry.record);
            match actual {
                Some(actual) => self.check_entry(offset, actual)?,
                None => None,
            }
            .ok_or_else(|| format!("local offset {offset} changed during replication; retry"))?
        };
        file.sync_all()?;
        self.sync_dir()?;
        Ok(())
    }

    pub fn begin_put(&self, offset: u64, entry: &Entry) -> Result<()> {
        debug_assert_eq!(offset, self.confirmed());
        self.ensure_durable(offset, entry)?;
        // A PUT may still take effect after a timeout and client exit. Keep its
        // bytes independently of the repairable segment until publication.
        if let Some((previous, record)) = self.dispatch()?
            && previous == offset
        {
            if record != entry.record {
                return Err(format!("WAL corruption: pending PUT differs at {offset}").into());
            }
        } else {
            self.replace(DISPATCH, &encode_frame(offset, &entry.record))?;
        }
        Ok(())
    }

    pub fn publish(&mut self, offset: u64, entry: &Entry) -> Result<()> {
        if offset < self.confirmed() {
            return Ok(()); // another process published this immutable prefix
        }
        if offset != self.confirmed() {
            return Err(format!("cannot publish noncontiguous offset {offset}").into());
        }
        self.ensure_durable(offset, entry)?;
        self.store_progress(Progress {
            confirmed: offset + 1,
            ..self.progress
        })
    }
}

fn ensure_dir(path: &Path) -> io::Result<()> {
    if path.as_os_str().is_empty() || path.parent().is_none() {
        return Ok(());
    }
    let parent = path.parent().unwrap();
    ensure_dir(parent)?;
    if !path.is_dir() {
        match fs::create_dir(path) {
            Ok(()) => (),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists && path.is_dir() => (),
            Err(e) => return Err(e),
        }
    }
    sync_directory(if parent.as_os_str().is_empty() {
        Path::new(".")
    } else {
        parent
    })
}

fn sync_directory(path: &Path) -> io::Result<()> {
    File::open(path)?.sync_all()
}

/// True when a structurally intact later frame proves that the damage is not
/// confined to the terminal frame. Search in bounded chunks with magic overlap.
fn has_later_frame(
    file: &mut (impl Read + Seek),
    mut start: u64,
    end: u64,
    damaged_offset: u64,
) -> io::Result<bool> {
    let mut bytes = [0; 16 * 1024];
    while end.saturating_sub(start) >= MAGIC.len() as u64 {
        let count = (end - start).min(bytes.len() as u64) as usize;
        file.seek(SeekFrom::Start(start))?;
        file.read_exact(&mut bytes[..count])?;
        for (index, window) in bytes[..count].windows(MAGIC.len()).enumerate() {
            if window == MAGIC
                && let Some(frame) = read_frame(file, start + index as u64, end)?
                && frame.offset > damaged_offset
            {
                return Ok(true);
            }
        }
        start += (count - (MAGIC.len() - 1)) as u64;
    }
    Ok(false)
}
