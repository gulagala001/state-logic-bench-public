use std::{
    fs::{self, File, OpenOptions},
    io,
    path::{Path, PathBuf},
};

pub struct Workspace {
    pub root: PathBuf,
    pub state: PathBuf,
    _guard: File,
}

impl Workspace {
    pub fn open(root: &Path, state: &Path, create: bool) -> io::Result<Self> {
        if create {
            fs::create_dir_all(root)?;
        }
        if !fs::symlink_metadata(root)?.is_dir() {
            return Err(io::Error::other("root must be an ordinary directory"));
        }
        let root = root.canonicalize()?;
        // Resolve the existing part first so an invalid state path never creates
        // directories inside the working tree, even through an alias.
        let state = absolute_candidate(state)?;
        if state.starts_with(&root) || root.starts_with(&state) {
            return Err(io::Error::other(
                "root and state must be separate directories",
            ));
        }
        if create {
            fs::create_dir_all(&state)?;
        }
        let guard = OpenOptions::new()
            .create(true)
            .truncate(false)
            .write(true)
            .open(state.join("access"))?;
        guard.lock()?;
        Ok(Self {
            root,
            state,
            _guard: guard,
        })
    }
}

fn absolute_candidate(path: &Path) -> io::Result<PathBuf> {
    match path.canonicalize() {
        Ok(path) => Ok(path),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            let name = path.file_name().ok_or(e)?;
            let parent = path
                .parent()
                .filter(|p| !p.as_os_str().is_empty())
                .unwrap_or(Path::new("."));
            Ok(absolute_candidate(parent)?.join(name))
        }
        Err(e) => Err(e),
    }
}
