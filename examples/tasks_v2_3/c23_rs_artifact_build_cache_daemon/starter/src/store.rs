use crate::{http, sha256};
use std::fs::{self, File};
use std::io::{self, Read, Seek, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

#[derive(Clone)]
pub struct Store(PathBuf);

pub struct Entry {
    pub digest: String,
    pub length: u64,
    pub file: File,
}

impl Entry {
    pub fn verify(&mut self) -> io::Result<bool> {
        let digest = sha256::digest(&mut self.file)?;
        self.file.rewind()?;
        Ok(digest == self.digest)
    }
}

struct Staged {
    path: PathBuf,
    file: File,
}

impl Drop for Staged {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

fn exists(path: &Path) -> io::Result<bool> {
    path.try_exists()
}

impl Store {
    pub fn new(root: PathBuf) -> Self {
        Self(root)
    }

    pub fn init(&self) -> io::Result<()> {
        for name in ["keys", "files", "staging", "pins"] {
            fs::create_dir_all(self.0.join(name))?;
        }
        Ok(())
    }

    pub fn claimed_digest(&self, key: &str) -> io::Result<Option<String>> {
        match fs::read_to_string(self.0.join("keys").join(key)) {
            Ok(digest) if http::valid_digest(&digest) => Ok(Some(digest)),
            Ok(_) => Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "bad cache metadata",
            )),
            Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(err) => Err(err),
        }
    }

    pub fn get(&self, key: &str) -> io::Result<Option<Entry>> {
        let Some(digest) = self.claimed_digest(key)? else {
            return Ok(None);
        };
        let file = File::open(self.0.join("files").join(key))?;
        let length = file.metadata()?.len();
        Ok(Some(Entry {
            digest,
            length,
            file,
        }))
    }

    fn stage(&self, length: u64, input: &mut impl Read) -> io::Result<Staged> {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let mut staged = loop {
            let n = NEXT.fetch_add(1, Ordering::Relaxed);
            let path = self
                .0
                .join("staging")
                .join(format!("{}-{n}", std::process::id()));
            match File::options()
                .read(true)
                .write(true)
                .create_new(true)
                .open(&path)
            {
                Ok(file) => break Staged { path, file },
                Err(err) if err.kind() == io::ErrorKind::AlreadyExists => continue,
                Err(err) => return Err(err),
            }
        };
        if io::copy(&mut input.take(length), &mut staged.file)? != length {
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "short artifact body",
            ));
        }
        staged.file.sync_all()?;
        staged.file.rewind()?;
        Ok(staged)
    }

    pub fn save(
        &self,
        key: &str,
        digest: &str,
        length: u64,
        input: &mut impl Read,
        verify: bool,
    ) -> io::Result<Option<Entry>> {
        let mut staged = self.stage(length, input)?;
        if verify {
            let observed = sha256::digest(&mut staged.file)?;
            if observed != digest {
                return Ok(None);
            }
        }
        fs::rename(&staged.path, self.0.join("files").join(key))?;
        let mut metadata = File::create(self.0.join("keys").join(key))?;
        metadata.write_all(digest.as_bytes())?;
        metadata.sync_all()?;
        self.get(key)
    }

    pub fn pin(&self, key: &str, enable: bool) -> io::Result<bool> {
        let Some(mut entry) = self.get(key)? else {
            return Ok(false);
        };
        if !entry.verify()? {
            return Ok(false);
        }
        let path = self.0.join("pins").join(key);
        if enable {
            File::create(path)?.sync_all()?;
        } else if exists(&path)? {
            fs::remove_file(path)?;
        }
        Ok(true)
    }

    pub fn touch(&self, key: &str) -> io::Result<()> {
        File::options()
            .write(true)
            .open(self.0.join("keys").join(key))?
            .set_modified(std::time::SystemTime::now())
    }

    pub fn plan(&self, quota: u64) -> io::Result<Vec<String>> {
        let files = match fs::read_dir(self.0.join("files")) {
            Ok(files) => files,
            Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(vec![]),
            Err(err) => return Err(err),
        };
        let mut total = 0u64;
        let mut choices = Vec::new();
        for file in files {
            let file = file?;
            let Ok(key) = file.file_name().into_string() else {
                continue;
            };
            if !http::valid_key(&key) || !file.file_type()?.is_file() {
                continue;
            }
            let stat = file.metadata()?;
            total = total.saturating_add(stat.len());
            if !exists(&self.0.join("pins").join(&key))? {
                let time = fs::metadata(self.0.join("keys").join(&key))
                    .and_then(|m| m.modified())
                    .or_else(|_| stat.modified())?;
                choices.push((time, key, stat.len()));
            }
        }
        choices.sort_unstable();
        let mut keys = Vec::new();
        for (_, key, bytes) in choices {
            if total <= quota {
                break;
            }
            total -= bytes;
            keys.push(key);
        }
        Ok(keys)
    }

    pub fn evict(&self, keys: &[String]) -> io::Result<()> {
        for key in keys {
            for name in ["keys", "files"] {
                match fs::remove_file(self.0.join(name).join(key)) {
                    Ok(()) => (),
                    Err(err) if err.kind() == io::ErrorKind::NotFound => (),
                    Err(err) => return Err(err),
                }
            }
        }
        Ok(())
    }
}
