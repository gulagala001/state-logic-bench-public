use crate::lock::Workspace;
use std::{
    collections::BTreeMap,
    ffi::OsStr,
    fs::{self, File},
    io::{self, Write},
    os::unix::ffi::OsStrExt,
    path::{Path, PathBuf},
};

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Entry {
    Dir,
    File(u64),
}

pub type Tree = BTreeMap<PathBuf, Entry>;

pub fn sync_dir(dir: &Path) -> io::Result<()> {
    File::open(dir)?.sync_all()
}

pub fn save(path: &Path, data: &[u8]) -> io::Result<()> {
    let mut out = File::create(path)?;
    out.write_all(data)?;
    out.sync_all()
}

pub fn discard(path: &Path) -> io::Result<()> {
    match fs::remove_dir_all(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        result => result,
    }
}

pub fn initialize(ws: &Workspace, tree: &Tree) -> io::Result<()> {
    let stage = ws.state.join("new-base");
    discard(&stage)?;
    fs::create_dir(&stage)?;
    save(&stage.join("root"), ws.root.as_os_str().as_bytes())?;
    let mut bytes = Vec::new();
    for (path, entry) in tree {
        match entry {
            Entry::Dir => bytes.push(b'd'),
            Entry::File(hash) => {
                bytes.push(b'f');
                bytes.extend_from_slice(&hash.to_le_bytes());
            }
        }
        bytes.extend_from_slice(path.as_os_str().as_bytes());
        bytes.push(0);
    }
    save(&stage.join("tree"), &bytes)?;
    sync_dir(&stage)?;
    fs::rename(stage, ws.state.join("base"))?;
    sync_dir(&ws.state)
}

pub fn baseline(ws: &Workspace) -> io::Result<Tree> {
    let base = ws.state.join("base");
    let root = fs::read(base.join("root"))?;
    if root != ws.root.as_os_str().as_bytes() {
        return Err(io::Error::other("state belongs to another root"));
    }
    let bytes = fs::read(base.join("tree"))?;
    let mut tree = Tree::new();
    let mut input = bytes.as_slice();
    let invalid = || io::Error::other("invalid saved tree");
    while let Some((&tag, rest)) = input.split_first() {
        let (entry, rest) = match tag {
            b'd' => (Entry::Dir, rest),
            b'f' if rest.len() >= 8 => (
                Entry::File(u64::from_le_bytes(
                    rest[..8].try_into().map_err(|_| invalid())?,
                )),
                &rest[8..],
            ),
            _ => return Err(invalid()),
        };
        let end = rest.iter().position(|&b| b == 0).ok_or_else(invalid)?;
        let path = PathBuf::from(OsStr::from_bytes(&rest[..end]));
        if path.as_os_str().is_empty()
            || path
                .components()
                .any(|part| !matches!(part, std::path::Component::Normal(_)))
            || tree.insert(path, entry).is_some()
        {
            return Err(invalid());
        }
        input = &rest[end + 1..];
    }
    Ok(tree)
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Phase {
    Applying,
    Committed,
    Undoing,
    RolledBack,
}

impl Phase {
    pub fn label(self) -> &'static str {
        match self {
            Self::Applying => "applying",
            Self::Committed => "committed",
            Self::Undoing => "undoing",
            Self::RolledBack => "rolled_back",
        }
    }
}

pub struct Record {
    pub dir: PathBuf,
    pub id: String,
    pub raw: Vec<u8>,
    pub phase: Phase,
}

impl Record {
    pub fn load(dir: PathBuf) -> io::Result<Self> {
        let id = fs::read_to_string(dir.join("id"))?;
        let raw = fs::read(dir.join("manifest"))?;
        let phase = match fs::read_to_string(dir.join("phase"))?.as_str() {
            "applying" => Phase::Applying,
            "committed" => Phase::Committed,
            "undoing" => Phase::Undoing,
            "rolled_back" => Phase::RolledBack,
            _ => return Err(io::Error::other("invalid transaction phase")),
        };
        Ok(Self {
            dir,
            id,
            raw,
            phase,
        })
    }

    pub fn mark(&self, phase: Phase) -> io::Result<()> {
        let temp = self.dir.join("next-phase");
        save(&temp, phase.label().as_bytes())?;
        fs::rename(temp, self.dir.join("phase"))?;
        sync_dir(&self.dir)
    }

    pub fn backup(&self, index: usize) -> PathBuf {
        self.dir.join("before").join(index.to_string())
    }

    pub fn tidy(&self) -> io::Result<()> {
        match fs::remove_file(self.dir.join("next-phase")) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => (),
            result => result?,
        }
        if self.phase == Phase::RolledBack {
            discard(&self.dir.join("before"))?;
        }
        Ok(())
    }
}

pub fn records(state: &Path) -> io::Result<Vec<Record>> {
    let mut dirs = BTreeMap::new();
    for entry in fs::read_dir(state)? {
        let entry = entry?;
        if let Some(n) = entry
            .file_name()
            .to_str()
            .and_then(|s| s.strip_prefix("tx-"))
            .and_then(|s| s.parse::<usize>().ok())
        {
            if dirs.insert(n, entry.path()).is_some() {
                return Err(io::Error::other("duplicate transaction sequence"));
            }
        }
    }
    dirs.into_iter()
        .enumerate()
        .map(|(expected, (n, path))| {
            if expected != n {
                return Err(io::Error::other("missing transaction record"));
            }
            Record::load(path)
        })
        .collect()
}
