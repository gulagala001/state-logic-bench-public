//! On-disk repository. The durable binding of key to digest is separate from
//! the blob's residency. Eviction can discard payloads without forgetting an
//! immutable binding, a remote receipt, or another key's relationship to it.
//!
//! Lock order: optional key flight -> object use -> optional writer -> metadata. No
//! metadata lock spans a body transfer, hash pass, remote request or review.
//! Lock files are stable inodes (never renamed or removed).

use crate::http::{invalid, valid_digest, valid_key};
use crate::sha256::Sha256;
use std::fs::{self, File, OpenOptions, TryLockError};
use std::io::{self, Read, Seek, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

static SEQ: AtomicU64 = AtomicU64::new(0);

fn now() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos()
}

fn unique_name() -> String {
    format!(
        "{}-{}-{}",
        std::process::id(),
        now(),
        SEQ.fetch_add(1, Ordering::Relaxed)
    )
}

fn exists(err: &io::Error) -> bool {
    err.kind() != io::ErrorKind::NotFound
}

pub fn try_exclusive(file: File) -> io::Result<Option<File>> {
    match file.try_lock() {
        Ok(()) => Ok(Some(file)),
        Err(TryLockError::WouldBlock) => Ok(None),
        Err(TryLockError::Error(e)) => Err(e),
    }
}

pub fn sync_dir(path: &Path) -> io::Result<()> {
    File::open(path)?.sync_all()
}

fn write_atomic(dir: &Path, target: &Path, text: &str, durable: bool) -> io::Result<()> {
    let temp = dir.join(format!(".{}", unique_name()));
    let mut file = OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(&temp)?;
    let result = (|| {
        file.write_all(text.as_bytes())?;
        if durable {
            file.sync_all()?;
        }
        fs::rename(&temp, target)?;
        if durable {
            sync_dir(dir)?;
        }
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(temp);
    }
    result
}

#[derive(Clone, Debug)]
pub struct Record {
    pub digest: String,
    pub len: u64,
    pub pending: bool,
    pub pinned: bool,
}

impl Record {
    fn decode(s: &str) -> io::Result<Self> {
        let mut fields = s.split_ascii_whitespace();
        let digest = fields
            .next()
            .filter(|s| valid_digest(s))
            .ok_or_else(|| invalid("bad binding digest"))?;
        let len = fields
            .next()
            .and_then(|s| s.parse().ok())
            .ok_or_else(|| invalid("bad binding length"))?;
        let mut flag = || match fields.next() {
            Some("0") => Ok(false),
            Some("1") => Ok(true),
            _ => Err(invalid("bad binding flag")),
        };
        let pending = flag()?;
        let pinned = flag()?;
        if fields.next().is_some() {
            return Err(invalid("extra binding fields"));
        }
        Ok(Self {
            digest: digest.to_owned(),
            len,
            pending,
            pinned,
        })
    }

    fn encode(&self) -> String {
        format!(
            "{} {} {} {}\n",
            self.digest,
            self.len,
            u8::from(self.pending),
            u8::from(self.pinned)
        )
    }

    pub fn matches(&self, digest: &str, len: u64) -> bool {
        self.digest == digest && self.len == len
    }
}

#[derive(Clone)]
pub struct Repo {
    root: PathBuf,
}

pub struct Stage {
    dir: PathBuf,
    pub file: File,
    _lease: File,
}

#[derive(Debug)]
pub enum IngestError {
    Incomplete,
    Mismatch,
    Disk(io::Error),
}

impl Stage {
    pub fn path(&self) -> PathBuf {
        self.dir.join("body")
    }

    pub fn ingest(
        &mut self,
        mut body: impl Read,
        len: u64,
        digest: &str,
    ) -> Result<(), IngestError> {
        let mut sha = Sha256::new();
        let mut remaining = len;
        let mut buf = [0u8; 64 * 1024];
        while remaining != 0 {
            let limit = remaining.min(buf.len() as u64) as usize;
            let n = loop {
                match body.read(&mut buf[..limit]) {
                    Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                    result => break result.map_err(|_| IngestError::Incomplete)?,
                }
            };
            if n == 0 {
                return Err(IngestError::Incomplete);
            }
            self.file.write_all(&buf[..n]).map_err(IngestError::Disk)?;
            sha.update(&buf[..n]);
            remaining -= n as u64;
        }
        if sha.finish() != digest {
            return Err(IngestError::Mismatch);
        }
        self.file.sync_all().map_err(IngestError::Disk)
    }
}

impl Drop for Stage {
    fn drop(&mut self) {
        // Keep the lease until after removing both the stage and its name.
        let _ = remove_stage(&self.dir);
    }
}

/// Unlink the bulk file before the lease. If cleanup itself is killed, the
/// next collector can still lock any stage that occupies significant space.
pub fn remove_stage(dir: &Path) -> io::Result<()> {
    match fs::remove_file(dir.join("body")) {
        Ok(()) => (),
        Err(e) if !exists(&e) => (),
        Err(e) => return Err(e),
    }
    match fs::remove_dir_all(dir) {
        Ok(()) => Ok(()),
        Err(e) if !exists(&e) => Ok(()),
        Err(e) => Err(e),
    }
}

pub struct Blob {
    pub file: File,
    _use: File,
}

pub enum Local {
    Valid(Blob),
    Absent,
    Corrupt,
}

pub struct Protection {
    pub aliases: Vec<String>,
    pub protected: bool,
}

impl Repo {
    pub fn new(root: PathBuf) -> Self {
        Self { root }
    }

    pub fn initialize(&self) -> io::Result<()> {
        fs::create_dir_all(&self.root)?;
        for name in [
            "bindings",
            "objects",
            "aliases",
            "access",
            "stages",
            "key-flights",
            "push-flights",
            "object-use",
            "object-writers",
            "object-meta",
        ] {
            fs::create_dir_all(self.root.join(name))?;
        }
        sync_dir(&self.root)?;
        if let Some(parent) = self.root.parent().filter(|p| !p.as_os_str().is_empty()) {
            sync_dir(parent)?;
        }
        Ok(())
    }

    fn lock_file(&self, group: &str, id: &str) -> io::Result<File> {
        OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(self.root.join(group).join(id))
    }

    pub fn key_flight(&self, key: &str) -> io::Result<File> {
        let lock = self.lock_file("key-flights", key)?;
        lock.lock()?;
        Ok(lock)
    }

    pub fn try_push_flight(&self, key: &str) -> io::Result<Option<File>> {
        try_exclusive(self.lock_file("push-flights", key)?)
    }

    pub fn gc_lock(&self) -> io::Result<Option<File>> {
        let lock = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(self.root.join("gc.lock"));
        match lock {
            Ok(lock) => {
                lock.lock()?;
                Ok(Some(lock))
            }
            Err(e) if !exists(&e) => Ok(None),
            Err(e) => Err(e),
        }
    }

    pub fn object_path(&self, digest: &str) -> PathBuf {
        self.root.join("objects").join(digest)
    }

    pub fn try_object_use(&self, digest: &str) -> io::Result<Option<File>> {
        // A payload can only have been published after both lock files exist.
        // Do not create anything while taking inventory during review.
        let file = match OpenOptions::new()
            .read(true)
            .write(true)
            .open(self.root.join("object-use").join(digest))
        {
            Ok(file) => file,
            Err(e) if !exists(&e) => return Ok(None),
            Err(e) => return Err(e),
        };
        try_exclusive(file)
    }

    pub fn try_object_meta(&self, digest: &str) -> io::Result<Option<File>> {
        let file = match OpenOptions::new()
            .read(true)
            .write(true)
            .open(self.root.join("object-meta").join(digest))
        {
            Ok(file) => file,
            Err(e) if !exists(&e) => return Ok(None),
            Err(e) => return Err(e),
        };
        try_exclusive(file)
    }

    fn object_meta(&self, digest: &str) -> io::Result<File> {
        let lock = self.lock_file("object-meta", digest)?;
        lock.lock()?;
        Ok(lock)
    }

    pub fn read_record(&self, key: &str) -> io::Result<Option<Record>> {
        match fs::read_to_string(self.root.join("bindings").join(key)) {
            Ok(s) => Record::decode(&s).map(Some),
            Err(e) if !exists(&e) => Ok(None),
            Err(e) => Err(e),
        }
    }

    fn save_record(&self, key: &str, record: &Record) -> io::Result<()> {
        let dir = self.root.join("bindings");
        write_atomic(&dir, &dir.join(key), &record.encode(), true)
    }

    pub fn stage(&self) -> io::Result<Stage> {
        let dir = self.root.join("stages").join(unique_name());
        fs::create_dir(&dir)?;
        let result = (|| {
            let lease = OpenOptions::new()
                .create_new(true)
                .read(true)
                .write(true)
                .open(dir.join("lease"))?;
            lease.lock()?;
            // A visible body always has an already-locked lease. GC ignores
            // entries without a body, which contain no abandoned payload.
            let file = OpenOptions::new()
                .create_new(true)
                .read(true)
                .write(true)
                .open(dir.join("body"))?;
            Ok(Stage {
                dir: dir.clone(),
                file,
                _lease: lease,
            })
        })();
        if result.is_err() {
            let _ = fs::remove_dir_all(&dir);
        }
        result
    }

    pub fn open_local(&self, record: &Record) -> io::Result<Local> {
        let lock = self.lock_file("object-use", &record.digest)?;
        lock.lock_shared()?;
        match self.open_checked(record)? {
            Some(Ok(file)) => Ok(Local::Valid(Blob { file, _use: lock })),
            Some(Err(())) => Ok(Local::Corrupt),
            None => Ok(Local::Absent),
        }
    }

    fn open_checked(&self, record: &Record) -> io::Result<Option<Result<File, ()>>> {
        let mut file = match File::open(self.object_path(&record.digest)) {
            Ok(file) => file,
            Err(e) if !exists(&e) => return Ok(None),
            Err(e) => return Err(e),
        };
        if file.metadata()?.len() != record.len {
            return Ok(Some(Err(())));
        }
        let mut sha = Sha256::new();
        let mut buf = [0u8; 64 * 1024];
        let mut total = 0u64;
        loop {
            let n = match file.read(&mut buf) {
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                res => res?,
            };
            if n == 0 {
                break;
            }
            sha.update(&buf[..n]);
            total = total
                .checked_add(n as u64)
                .ok_or_else(|| invalid("object length overflow"))?;
        }
        if total != record.len || sha.finish() != record.digest {
            return Ok(Some(Err(())));
        }
        file.rewind()?;
        Ok(Some(Ok(file)))
    }

    /// Called under the key flight with a fully validated, synced stage. Alias
    /// registration precedes the binding (a crash can leave an inert marker,
    /// but not a binding invisible to GC). A crash after blob publication but
    /// before binding leaves an unreferenced blob, also eligible for GC.
    pub fn publish(&self, key: &str, stage: &Stage, record: &Record) -> io::Result<Blob> {
        let lock = self.lock_file("object-use", &record.digest)?;
        lock.lock_shared()?;
        // Pre-create the stable metadata lock before publishing any bytes, so
        // even an orphaned blob from a killed publisher is collectible.
        let meta = self.lock_file("object-meta", &record.digest)?;
        let writer = self.lock_file("object-writers", &record.digest)?;
        writer.lock()?;
        let file = match self.open_checked(record)? {
            Some(Ok(file)) => file,
            _ => {
                // Never modify an existing inode. Readers already holding a
                // valid file descriptor can keep sending from it during repair.
                fs::rename(stage.path(), self.object_path(&record.digest))?;
                sync_dir(&self.root.join("objects"))?;
                File::open(self.object_path(&record.digest))?
            }
        };
        meta.lock()?;
        let aliases = self.root.join("aliases");
        let dir = aliases.join(&record.digest);
        fs::create_dir_all(&dir)?;
        File::create(dir.join(key))?.sync_all()?;
        sync_dir(&dir)?;
        sync_dir(&aliases)?;
        self.touch_locked(&record.digest)?;
        match self.read_record(key)? {
            Some(existing) if existing.matches(&record.digest, record.len) => (),
            Some(_) => return Err(invalid("binding changed while holding its key flight")),
            None => self.save_record(key, record)?,
        }
        Ok(Blob { file, _use: lock })
    }

    pub fn set_pin(&self, key: &str, pin: bool) -> io::Result<bool> {
        let Some(record) = self.read_record(key)? else {
            return Ok(false);
        };
        let Local::Valid(_blob) = self.open_local(&record)? else {
            return Ok(false);
        };
        let _meta = self.object_meta(&record.digest)?;
        let mut current = self
            .read_record(key)?
            .ok_or_else(|| invalid("lost binding"))?;
        if current.pinned != pin {
            current.pinned = pin;
            self.save_record(key, &current)?;
        }
        Ok(true)
    }

    pub fn acknowledge(&self, key: &str, record: &Record) -> io::Result<()> {
        let _meta = self.object_meta(&record.digest)?;
        let mut current = self
            .read_record(key)?
            .ok_or_else(|| invalid("lost pending binding"))?;
        if !current.matches(&record.digest, record.len) {
            return Err(invalid("pending binding changed"));
        }
        if current.pending {
            current.pending = false;
            self.save_record(key, &current)?;
        }
        Ok(())
    }

    /// Call while holding a blob use lock. Atomically advance its persistent
    /// recency marker; use a monotone successor if the wall clock went back.
    pub fn touch(&self, digest: &str) -> io::Result<()> {
        let _meta = self.object_meta(digest)?;
        self.touch_locked(digest)
    }

    fn touch_locked(&self, digest: &str) -> io::Result<()> {
        let time = now().max(self.access_time(digest)?.saturating_add(1));
        let dir = self.root.join("access");
        write_atomic(&dir, &dir.join(digest), &time.to_string(), false)
    }

    pub fn access_time(&self, digest: &str) -> io::Result<u128> {
        match fs::read_to_string(self.root.join("access").join(digest)) {
            Ok(s) => s.parse().map_err(|_| invalid("bad recency marker")),
            Err(e) if !exists(&e) => Ok(0),
            Err(e) => Err(e),
        }
    }

    pub fn protection(&self, digest: &str) -> io::Result<Protection> {
        let mut aliases = Vec::new();
        let mut protected = false;
        for key in names(&self.root.join("aliases").join(digest))? {
            if !valid_key(&key) {
                continue;
            }
            if let Some(record) = self.read_record(&key)?
                && record.digest == digest
            {
                protected |= record.pending || record.pinned;
                aliases.push(key);
            }
        }
        Ok(Protection { aliases, protected })
    }

    pub fn key_names(&self) -> io::Result<Vec<String>> {
        Ok(names(&self.root.join("bindings"))?
            .into_iter()
            .filter(|name| valid_key(name))
            .collect())
    }

    pub fn object_names(&self) -> io::Result<Vec<String>> {
        Ok(names(&self.root.join("objects"))?
            .into_iter()
            .filter(|name| valid_digest(name))
            .collect())
    }

    pub fn stages(&self) -> io::Result<Vec<PathBuf>> {
        let stages = self.root.join("stages");
        Ok(names(&stages)?
            .into_iter()
            .map(|name| stages.join(name))
            .collect())
    }

    pub fn sync_objects(&self) -> io::Result<()> {
        sync_dir(&self.root.join("objects"))
    }
}

fn names(dir: &Path) -> io::Result<Vec<String>> {
    let entries = match fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(e) if !exists(&e) => return Ok(Vec::new()),
        Err(e) => return Err(e),
    };
    let mut result = Vec::new();
    for entry in entries {
        let entry = entry?;
        if let Ok(name) = entry.file_name().into_string() {
            result.push(name);
        }
    }
    Ok(result)
}
