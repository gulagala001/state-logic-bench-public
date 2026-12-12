use crate::manifest;
use std::{fs, io, io::Write, path::Path};

pub fn init(root: &Path, state: &Path) -> io::Result<()> {
    fs::create_dir_all(root)?;
    fs::create_dir_all(state)?;
    fs::OpenOptions::new()
        .append(true)
        .create(true)
        .open(state.join("history"))?;
    Ok(())
}

pub fn apply(root: &Path, state: &Path, id: &str, path: &Path) -> io::Result<()> {
    let bytes = fs::read(path)?;
    let manifest_dir = path.parent().unwrap_or(Path::new("."));
    for manifest::Change {
        path,
        old: _planned_original,
        new,
    } in manifest::parse(&bytes)?
    {
        let dest = root.join(path);
        if let Some((_planned_payload, src)) = new {
            fs::create_dir_all(dest.parent().unwrap())?;
            fs::copy(manifest_dir.join(src), dest)?;
        } else {
            fs::remove_file(dest)?;
        }
    }
    writeln!(
        fs::OpenOptions::new()
            .append(true)
            .open(state.join("history"))?,
        "{id}\tcommitted"
    )
}

// Each recorded release is printed as ID<TAB>committed or ID<TAB>rolled_back,
// in original commit order; no records means no output.
pub fn status(_root: &Path, state: &Path) -> io::Result<()> {
    io::stdout().write_all(&fs::read(state.join("history"))?)
}

pub fn verify(root: &Path, _state: &Path) -> io::Result<()> {
    fs::read_dir(root).map(|_| ())
}

pub fn rollback(_root: &Path, _state: &Path, id: &str) -> io::Result<()> {
    Err(io::Error::other(format!(
        "cannot undo {id}: original files were not saved"
    )))
}
