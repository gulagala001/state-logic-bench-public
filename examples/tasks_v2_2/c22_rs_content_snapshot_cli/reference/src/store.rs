use crate::{
    lock,
    snapshot::{self, Catalog, Entry, Hash, Tree},
};
use std::{
    collections::HashMap,
    fs::{self, File, OpenOptions},
    io::{self, BufWriter, Write},
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
};

pub struct Store<'a> {
    root: &'a Path,
}

// Normal errors remove scratch files promptly. A killed process leaves only
// unpublished state here, which a later prune can sweep.
struct Scratch(PathBuf);

impl Scratch {
    fn create(dir: &Path) -> io::Result<(Self, File)> {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        loop {
            let serial = NEXT.fetch_add(1, Ordering::Relaxed);
            let path = dir.join(format!("{}-{serial}", std::process::id()));
            match OpenOptions::new().write(true).create_new(true).open(&path) {
                Ok(file) => return Ok((Self(path), file)),
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(e),
            }
        }
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        // On exit the path may already have been published, or be collectible.
        let _ = fs::remove_file(&self.0);
    }
}

fn sync_dir(path: &Path) -> io::Result<()> {
    File::open(path)?.sync_all()
}

fn missing(id: &str) -> io::Error {
    io::Error::new(io::ErrorKind::NotFound, format!("no snapshot named {id}"))
}

impl<'a> Store<'a> {
    pub fn new(root: &'a Path) -> Self {
        Self { root }
    }

    fn index(&self) -> PathBuf {
        self.root.join("catalog")
    }
    fn chunks(&self) -> PathBuf {
        self.root.join("chunks")
    }
    fn pending(&self) -> PathBuf {
        self.root.join("pending")
    }

    pub fn init(&self) -> io::Result<()> {
        // Sync each new directory entry, including a newly created parent chain.
        fn mkdir(path: &Path) -> io::Result<()> {
            if path.is_dir() {
                return Ok(());
            }
            let parent = path
                .parent()
                .filter(|p| !p.as_os_str().is_empty())
                .unwrap_or(Path::new("."));
            mkdir(parent)?;
            match fs::create_dir(path) {
                Ok(()) => sync_dir(parent),
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists && path.is_dir() => {
                    sync_dir(parent)
                }
                Err(e) => Err(e),
            }
        }
        mkdir(self.root)?;
        let _repo = lock::exclusive(self.root)?;
        mkdir(&self.chunks())?;
        mkdir(&self.pending())?;
        match self.index().try_exists()? {
            true => {
                self.load()?;
                Ok(())
            }
            false => self.save(&Catalog::new()),
        }
    }

    fn load(&self) -> io::Result<Catalog> {
        snapshot::decode(&fs::read(self.index())?)
    }

    fn save(&self, catalog: &Catalog) -> io::Result<()> {
        let (scratch, file) = Scratch::create(&self.pending())?;
        let mut out = file;
        snapshot::encode(catalog, &mut out)?;
        out.sync_all()?;
        fs::rename(&scratch.0, self.index())?;
        sync_dir(self.root)
    }

    fn put(&self, hash: Hash, bytes: &[u8]) -> io::Result<()> {
        let path = self.chunks().join(snapshot::hex(&hash));
        match fs::read(&path) {
            Ok(old) => {
                return if old == bytes {
                    Ok(())
                } else {
                    Err(snapshot::invalid("stored chunk does not match its address"))
                };
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => (),
            Err(e) => return Err(e),
        }
        let (scratch, mut file) = Scratch::create(&self.pending())?;
        file.write_all(bytes)?;
        file.sync_all()?;
        match fs::hard_link(&scratch.0, &path) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
                if fs::read(path)? == bytes {
                    Ok(())
                } else {
                    Err(snapshot::invalid("conflicting chunk contents"))
                }
            }
            Err(e) => Err(e),
        }
    }

    pub fn snapshot(&self, id: &str, source: &Path) -> io::Result<()> {
        if !fs::symlink_metadata(source)?.is_dir() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "source must be an ordinary directory",
            ));
        }
        let source = source.canonicalize()?;
        let root = self.root.canonicalize()?;
        if root.starts_with(&source) || source.starts_with(&root) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "source and repository must be separate",
            ));
        }
        // The lifetime guard pins chunks against collection, but independent
        // captures, verifies and restores can run at the same time.
        let _repo = lock::shared(self.root)?;
        self.index().metadata()?;
        let tree = snapshot::capture(&source, |hash, bytes| self.put(hash, bytes))?;
        sync_dir(&self.chunks())?;
        let _catalog = lock::exclusive(&self.pending())?;
        let mut catalog = self.load()?;
        if let Some(old) = catalog.get(id) {
            if old == &tree {
                return Ok(());
            }
            return Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                format!("snapshot {id} already has different contents"),
            ));
        }
        catalog.insert(id.to_owned(), tree);
        self.save(&catalog)
    }

    fn chunk(&self, hash: &Hash, len: usize) -> io::Result<Vec<u8>> {
        let name = snapshot::hex(hash);
        let data = fs::read(self.chunks().join(&name))
            .map_err(|e| io::Error::new(e.kind(), format!("cannot read chunk {name}: {e}")))?;
        if data.len() != len || snapshot::digest(&data) != *hash {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("corrupt chunk {name}"),
            ));
        }
        Ok(data)
    }

    pub fn restore(&self, id: &str, dest: &Path) -> io::Result<()> {
        let _repo = lock::shared(self.root)?;
        let catalog = self.load()?;
        let tree = catalog.get(id).ok_or_else(|| missing(id))?;
        let parent = dest
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        if parent
            .canonicalize()?
            .starts_with(self.root.canonicalize()?)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "restore destination is inside repository",
            ));
        }
        fs::create_dir(dest)?;
        if let Err(e) = self.materialize(tree, dest) {
            // Remove only the new destination we own; report a cleanup failure too.
            return match fs::remove_dir_all(dest) {
                Ok(()) => Err(e),
                Err(cleanup) => Err(io::Error::new(
                    e.kind(),
                    format!("{e}; could not clean restore: {cleanup}"),
                )),
            };
        }
        Ok(())
    }

    fn materialize(&self, tree: &Tree, dest: &Path) -> io::Result<()> {
        for (path, entry) in tree {
            let path = dest.join(path);
            match entry {
                Entry::Directory => fs::create_dir(&path)?,
                Entry::File { size, chunks } => {
                    let mut out = BufWriter::new(
                        OpenOptions::new()
                            .write(true)
                            .create_new(true)
                            .open(&path)?,
                    );
                    for (i, hash) in chunks.iter().enumerate() {
                        out.write_all(&self.chunk(hash, snapshot::expected_len(*size, i))?)?;
                    }
                    out.flush()?;
                }
            }
        }
        Ok(())
    }

    pub fn forget(&self, id: &str) -> io::Result<()> {
        let _repo = lock::shared(self.root)?;
        let _catalog = lock::exclusive(&self.pending())?;
        let mut catalog = self.load()?;
        catalog.remove(id).ok_or_else(|| missing(id))?;
        self.save(&catalog)
    }

    pub fn prune(&self) -> io::Result<()> {
        let _repo = lock::exclusive(self.root)?;
        let live = snapshot::referenced(&self.load()?);
        // A killed committer might have published a catalog but not synced its
        // directory yet. Make the observed catalog durable before unlinking.
        sync_dir(self.root)?;
        for entry in fs::read_dir(self.chunks())? {
            let entry = entry?;
            if !live.contains(entry.file_name().to_str().unwrap_or_default()) {
                fs::remove_file(entry.path())?;
            }
        }
        for entry in fs::read_dir(self.pending())? {
            fs::remove_file(entry?.path())?;
        }
        sync_dir(&self.chunks())?;
        sync_dir(&self.pending())
    }

    pub fn verify(&self) -> io::Result<()> {
        let _repo = lock::shared(self.root)?;
        let mut checked = HashMap::new();
        for tree in self.load()?.values() {
            for entry in tree.values() {
                if let Entry::File { size, chunks } = entry {
                    for (i, hash) in chunks.iter().enumerate() {
                        let len = snapshot::expected_len(*size, i);
                        if let Some(previous) = checked.get(hash) {
                            if *previous != len {
                                return Err(snapshot::invalid("inconsistent chunk lengths"));
                            }
                        } else {
                            self.chunk(hash, len)?;
                            checked.insert(*hash, len);
                        }
                    }
                }
            }
        }
        Ok(())
    }
}
