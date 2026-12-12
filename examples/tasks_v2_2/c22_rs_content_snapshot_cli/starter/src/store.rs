use crate::snapshot::{self, Catalog, Entry};
use std::{
    collections::BTreeSet,
    fs::{self, File, OpenOptions},
    io::{self, Write},
    path::{Path, PathBuf},
};

pub struct Store<'a> {
    root: &'a Path,
}

fn missing(id: &str) -> io::Error {
    io::Error::new(io::ErrorKind::NotFound, format!("no snapshot named {id}"))
}

impl<'a> Store<'a> {
    pub fn new(root: &'a Path) -> Self {
        Self { root }
    }
    fn index(&self) -> PathBuf {
        self.root.join("index")
    }
    fn chunks(&self) -> PathBuf {
        self.root.join("chunks")
    }
    fn garbage(&self) -> PathBuf {
        self.root.join("garbage")
    }

    pub fn init(&self) -> io::Result<()> {
        fs::create_dir_all(self.chunks())?;
        if !self.index().try_exists()? {
            snapshot::write_index(&self.index(), &Catalog::new())?;
        }
        Ok(())
    }

    pub fn snapshot(&self, id: &str, source: &Path) -> io::Result<()> {
        let mut catalog = snapshot::read_index(&self.index())?;
        let tree = snapshot::capture(source, &self.chunks())?;
        if let Some(old) = catalog.get(id) {
            if old == &tree {
                return Ok(());
            }
            return Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                "snapshot ID already exists",
            ));
        }
        catalog.insert(id.to_owned(), tree);
        snapshot::write_index(&self.index(), &catalog)
    }

    pub fn restore(&self, id: &str, dest: &Path) -> io::Result<()> {
        let catalog = snapshot::read_index(&self.index())?;
        let tree = catalog.get(id).ok_or_else(|| missing(id))?;
        fs::create_dir(dest)?;
        for (path, entry) in tree {
            let path = dest.join(path);
            match entry {
                Entry::Directory => fs::create_dir(path)?,
                Entry::File(chunks) => {
                    let mut out = File::create(path)?;
                    for chunk in chunks {
                        out.write_all(&fs::read(self.chunks().join(chunk))?)?;
                    }
                }
            }
        }
        Ok(())
    }

    pub fn forget(&self, id: &str) -> io::Result<()> {
        let mut catalog = snapshot::read_index(&self.index())?;
        let old = catalog.remove(id).ok_or_else(|| missing(id))?;
        let mut garbage = OpenOptions::new()
            .create(true)
            .append(true)
            .open(self.garbage())?;
        for chunk in snapshot::hashes(&old) {
            writeln!(garbage, "{chunk}")?;
        }
        snapshot::write_index(&self.index(), &catalog)
    }

    pub fn prune(&self) -> io::Result<()> {
        let catalog = snapshot::read_index(&self.index())?;
        let live = snapshot::live_chunks(&catalog);
        let queued = match fs::read_to_string(self.garbage()) {
            Ok(text) => text,
            Err(e) if e.kind() == io::ErrorKind::NotFound => String::new(),
            Err(e) => return Err(e),
        };
        let retired: BTreeSet<_> = queued.lines().collect();
        for entry in fs::read_dir(self.chunks())? {
            let entry = entry?;
            let name = entry.file_name();
            let name = name.to_str().ok_or_else(snapshot::bad)?;
            if retired.contains(name) || !live.contains(name) {
                fs::remove_file(entry.path())?;
            }
        }
        if !queued.is_empty() {
            fs::remove_file(self.garbage())?;
        }
        Ok(())
    }

    pub fn verify(&self) -> io::Result<()> {
        let catalog = snapshot::read_index(&self.index())?;
        for chunk in snapshot::live_chunks(&catalog) {
            if snapshot::address(&fs::read(self.chunks().join(chunk))?) != chunk {
                return Err(io::Error::new(io::ErrorKind::InvalidData, "corrupt chunk"));
            }
        }
        Ok(())
    }
}
