use crate::{
    journal::{self, Entry, Phase, Record, Tree},
    lock::Workspace,
    manifest::{self, Change},
};
use std::{
    collections::BTreeSet,
    fs::{self, File, OpenOptions},
    io::{self, Read},
    path::{Path, PathBuf},
};

fn checksum(path: &Path) -> io::Result<u64> {
    let mut input = File::open(path)?;
    let mut buf = [0; 32 * 1024];
    let mut hash = 0xcbf29ce484222325_u64;
    loop {
        let n = input.read(&mut buf)?;
        if n == 0 {
            return Ok(hash);
        }
        for &byte in &buf[..n] {
            hash = (hash ^ u64::from(byte)).wrapping_mul(0x100000001b3);
        }
    }
}

fn scan(root: &Path) -> io::Result<Tree> {
    fn visit(root: &Path, rel: &Path, tree: &mut Tree) -> io::Result<()> {
        for entry in fs::read_dir(root.join(rel))? {
            let entry = entry?;
            let path = rel.join(entry.file_name());
            let kind = entry.file_type()?;
            if kind.is_dir() {
                visit(root, &path, tree)?;
                tree.insert(path, Entry::Dir);
            } else if kind.is_file() {
                let hash = checksum(&root.join(&path))?;
                tree.insert(path, Entry::File(hash));
            } else {
                return Err(io::Error::other(format!(
                    "unsupported tree entry: {}",
                    path.display()
                )));
            }
        }
        Ok(())
    }
    let mut tree = Tree::new();
    visit(root, Path::new(""), &mut tree)?;
    Ok(tree)
}

fn check_tree(ws: &Workspace, expected: &Tree) -> io::Result<()> {
    let actual = scan(&ws.root)?;
    if actual != *expected {
        let path = expected
            .keys()
            .chain(actual.keys())
            .find(|path| expected.get(*path) != actual.get(*path))
            .unwrap();
        return Err(io::Error::other(format!(
            "working tree drift at {}",
            path.display()
        )));
    }
    Ok(())
}

struct Plan {
    after: Tree,
    new_dirs: BTreeSet<PathBuf>,
}

fn plan(before: &Tree, changes: &[Change<'_>]) -> io::Result<Plan> {
    let mut after = before.clone();
    let mut new_dirs = BTreeSet::new();
    let targets: BTreeSet<_> = changes
        .iter()
        .map(|change| Path::new(change.path))
        .collect();
    if targets.len() != changes.len() {
        return Err(io::Error::other("duplicate target in manifest"));
    }
    for change in changes {
        let path = Path::new(change.path);
        if before.get(path).copied() != change.old.map(Entry::File) {
            return Err(io::Error::other(format!(
                "precondition failed for {}",
                change.path
            )));
        }
        for parent in path
            .ancestors()
            .skip(1)
            .filter(|p| !p.as_os_str().is_empty())
        {
            if targets.contains(parent) || matches!(before.get(parent), Some(Entry::File(_))) {
                return Err(io::Error::other(format!(
                    "not a directory: {}",
                    parent.display()
                )));
            }
            if !before.contains_key(parent) {
                new_dirs.insert(parent.to_path_buf());
            }
        }
        if let Some((hash, _)) = change.new {
            after.insert(path.to_path_buf(), Entry::File(hash));
        } else {
            after.remove(path);
        }
    }
    after.extend(new_dirs.iter().cloned().map(|p| (p, Entry::Dir)));
    Ok(Plan { after, new_dirs })
}

fn payload(parent: &Path, rel: &Path) -> io::Result<PathBuf> {
    let mut path = parent.to_path_buf();
    let mut parts = rel.components().peekable();
    while let Some(part) = parts.next() {
        path.push(part);
        let kind = fs::symlink_metadata(&path)?.file_type();
        if (parts.peek().is_some() && !kind.is_dir()) || (parts.peek().is_none() && !kind.is_file())
        {
            return Err(io::Error::other(format!(
                "invalid payload path {}",
                path.display()
            )));
        }
    }
    Ok(path)
}

// Write a fresh inode for ordinary replacements and restorations so the tool
// does not edit other names that happen to hard-link to the old file.
fn copy_new(src: &Path, dest: &Path) -> io::Result<()> {
    let mut input = File::open(src)?;
    let mut output = OpenOptions::new().write(true).create_new(true).open(dest)?;
    io::copy(&mut input, &mut output)?;
    output.set_permissions(input.metadata()?.permissions())?;
    output.sync_all()
}

fn remove_file(path: &Path) -> io::Result<()> {
    match fs::remove_file(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        result => result,
    }
}

fn stage(
    ws: &Workspace,
    sequence: usize,
    id: &str,
    raw: &[u8],
    source: &Path,
    changes: &[Change<'_>],
) -> io::Result<Record> {
    let stage = ws.state.join("prep");
    let staged = ws.state.join("payloads");
    let result = (|| {
        fs::create_dir(&stage)?;
        fs::create_dir(stage.join("before"))?;
        fs::create_dir(&staged)?;
        for (i, change) in changes.iter().enumerate() {
            if let Some(hash) = change.old {
                let saved = stage.join("before").join(i.to_string());
                copy_new(&ws.root.join(change.path), &saved)?;
                if checksum(&saved)? != hash {
                    return Err(io::Error::other(format!(
                        "working tree drift at {}",
                        change.path
                    )));
                }
            }
            if let Some((hash, relative)) = change.new {
                let copied = staged.join(i.to_string());
                copy_new(&payload(source, relative)?, &copied)?;
                if checksum(&copied)? != hash {
                    return Err(io::Error::other(format!(
                        "payload checksum mismatch: {}",
                        relative.display()
                    )));
                }
            }
        }
        journal::sync_dir(&stage.join("before"))?;
        journal::save(&stage.join("id"), id.as_bytes())?;
        journal::save(&stage.join("manifest"), raw)?;
        journal::save(&stage.join("phase"), Phase::Applying.label().as_bytes())?;
        journal::sync_dir(&stage)?;
        let dir = ws.state.join(format!("tx-{sequence}"));
        fs::rename(&stage, &dir)?;
        journal::sync_dir(&ws.state)?;
        Record::load(dir)
    })();
    if let Err(error) = &result {
        for path in [&stage, &staged] {
            journal::discard(path)
                .map_err(|cleanup| io::Error::other(format!("{error}; cleanup: {cleanup}")))?;
        }
    }
    result
}

fn install(ws: &Workspace, changes: &[Change<'_>], intent: &Plan) -> io::Result<()> {
    for rel in &intent.new_dirs {
        let path = ws.root.join(rel);
        fs::create_dir(&path)?;
        journal::sync_dir(path.parent().unwrap())?;
    }
    for (i, change) in changes.iter().enumerate() {
        let path = ws.root.join(change.path);
        if change.old.is_some() {
            fs::remove_file(&path)?;
        }
        if change.new.is_some() {
            copy_new(&ws.state.join("payloads").join(i.to_string()), &path)?;
        }
        journal::sync_dir(path.parent().unwrap())?;
    }
    check_tree(ws, &intent.after)
}

// On case-insensitive filesystems an uncreated spelling can alias a name
// already present. For additions, remove only the literal name we installed.
fn literal_exists(root: &Path, relative: &Path) -> io::Result<bool> {
    let mut parent = root.to_path_buf();
    for component in relative.components() {
        let mut found = false;
        for entry in fs::read_dir(&parent)? {
            if entry?.file_name() == component.as_os_str() {
                found = true;
                break;
            }
        }
        if !found {
            return Ok(false);
        }
        parent.push(component);
    }
    Ok(true)
}

fn restore(
    ws: &Workspace,
    record: &Record,
    before: &Tree,
    intent: &Plan,
    changes: &[Change<'_>],
) -> io::Result<()> {
    for (i, change) in changes.iter().enumerate() {
        let rel = Path::new(change.path);
        let path = ws.root.join(rel);
        if let Some(old) = change.old {
            let backup = record.backup(i);
            if checksum(&backup)? != old {
                return Err(io::Error::other(format!(
                    "damaged recovery data for {}",
                    change.path
                )));
            }
            // Never try to overwrite an untouched pre-image. This also
            // lets recovery finish when the failed operation never had write
            // permission on this file's parent directory in the first place.
            if fs::symlink_metadata(&path).is_ok_and(|m| m.is_file())
                && checksum(&path)? == old
                && fs::metadata(&path)?.permissions() == fs::metadata(&backup)?.permissions()
            {
                continue;
            }
            remove_file(&path)?;
            copy_new(&backup, &path)?;
        } else if literal_exists(&ws.root, rel)? {
            fs::remove_file(&path)?;
        } else {
            continue;
        }
        journal::sync_dir(path.parent().unwrap())?;
    }
    for rel in intent.new_dirs.iter().rev() {
        if literal_exists(&ws.root, rel)? {
            let path = ws.root.join(rel);
            fs::remove_dir(&path)?;
            journal::sync_dir(path.parent().unwrap())?;
        }
    }
    check_tree(ws, before)?;
    record.mark(Phase::RolledBack)
}

fn settle(ws: &Workspace) -> io::Result<(Tree, Vec<Record>)> {
    let mut expected = journal::baseline(ws)?;
    // Preparation is disposable; once published, only the durable before
    // images are needed to resolve an incomplete mutation.
    journal::discard(&ws.state.join("prep"))?;
    journal::discard(&ws.state.join("payloads"))?;
    let mut history = journal::records(&ws.state)?;
    let count = history.len();
    for (i, record) in history.iter_mut().enumerate() {
        // An undone record no longer participates in the live chain. Its
        // preconditions can depend on an earlier release that was also undone.
        if record.phase == Phase::RolledBack {
            record.tidy()?;
            continue;
        }
        let changes = manifest::parse(&record.raw)?;
        let intent = plan(&expected, &changes)?;
        match record.phase {
            Phase::Committed => expected = intent.after,
            Phase::Applying | Phase::Undoing if i + 1 == count => {
                restore(ws, record, &expected, &intent, &changes)?;
                record.phase = Phase::RolledBack;
            }
            _ => {
                return Err(io::Error::other(
                    "unfinished transaction is not the latest record",
                ))
            }
        }
        record.tidy()?;
    }
    Ok((expected, history))
}

pub fn init(root: &Path, state: &Path) -> io::Result<()> {
    let ws = Workspace::open(root, state, true)?;
    if ws.state.join("base").try_exists()? {
        settle(&ws)?;
        Ok(())
    } else {
        journal::initialize(&ws, &scan(&ws.root)?)
    }
}

pub fn apply(root: &Path, state: &Path, id: &str, manifest: &Path) -> io::Result<()> {
    let ws = Workspace::open(root, state, false)?;
    let (before, history) = settle(&ws)?;
    let raw = fs::read(manifest)?;
    if let Some(existing) = history.iter().find(|record| record.id == id) {
        return if existing.raw == raw {
            Ok(())
        } else {
            Err(io::Error::other(format!(
                "conflicting manifest for transaction {id}"
            )))
        };
    }
    let changes = manifest::parse(&raw)?;
    let intent = plan(&before, &changes)?;
    check_tree(&ws, &before)?;
    let source = manifest.parent().unwrap_or(Path::new("."));
    let mut record = stage(&ws, history.len(), id, &raw, source, &changes)?;
    if let Err(err) = install(&ws, &changes, &intent) {
        restore(&ws, &record, &before, &intent, &changes).map_err(|recovery| {
            io::Error::other(format!("{err}; could not finish recovery: {recovery}"))
        })?;
        record.phase = Phase::RolledBack;
        record.tidy()?;
        journal::discard(&ws.state.join("payloads"))?;
        return Err(err);
    }
    record.mark(Phase::Committed)?;
    journal::discard(&ws.state.join("payloads"))
}

pub fn rollback(root: &Path, state: &Path, id: &str) -> io::Result<()> {
    let ws = Workspace::open(root, state, false)?;
    let (expected, history) = settle(&ws)?;
    let target = history
        .iter()
        .find(|record| record.id == id)
        .ok_or_else(|| io::Error::other(format!("unknown transaction {id}")))?;
    if target.phase == Phase::RolledBack {
        return Ok(());
    }
    let latest = history
        .iter()
        .rev()
        .find(|record| record.phase == Phase::Committed);
    if latest.map(|record| record.id.as_str()) != Some(id) {
        return Err(io::Error::other(
            "can only undo the latest applied transaction",
        ));
    }
    check_tree(&ws, &expected)?;
    let mut before = journal::baseline(&ws)?;
    for record in history.iter().take_while(|record| record.id != id) {
        if record.phase == Phase::Committed {
            before = plan(&before, &manifest::parse(&record.raw)?)?.after;
        }
    }
    let changes = manifest::parse(&target.raw)?;
    let intent = plan(&before, &changes)?;
    target.mark(Phase::Undoing)?;
    restore(&ws, target, &before, &intent, &changes)?;
    journal::discard(&target.dir.join("before"))
}

pub fn status(root: &Path, state: &Path) -> io::Result<()> {
    use std::io::Write;
    let ws = Workspace::open(root, state, false)?;
    let (_, history) = settle(&ws)?;
    let mut out = io::stdout().lock();
    for record in history {
        writeln!(out, "{}\t{}", record.id, record.phase.label())?;
    }
    Ok(())
}

pub fn verify(root: &Path, state: &Path) -> io::Result<()> {
    let ws = Workspace::open(root, state, false)?;
    let (expected, _) = settle(&ws)?;
    check_tree(&ws, &expected)
}
