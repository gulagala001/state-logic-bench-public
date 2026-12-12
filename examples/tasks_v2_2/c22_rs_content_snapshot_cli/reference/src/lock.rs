//! Lock stable directory handles, not an index inode that gets replaced.
use std::{fs::File, io, path::Path};

pub fn shared(path: &Path) -> io::Result<File> {
    let file = File::open(path)?;
    file.lock_shared()?;
    Ok(file)
}

pub fn exclusive(path: &Path) -> io::Result<File> {
    let file = File::open(path)?;
    file.lock()?;
    Ok(file)
}
