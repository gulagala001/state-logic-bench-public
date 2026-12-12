//! Inventory is advisory. Every unlink is authorized by the current state
//! under exclusive object use and metadata locks, not by a scan result.

use crate::repo::{Repo, remove_stage, try_exclusive};
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::Path;

struct Candidate {
    digest: String,
    aliases: Vec<String>,
    at: u128,
    len: u64,
}

fn size(path: &Path) -> io::Result<Option<u64>> {
    match fs::metadata(path) {
        Ok(meta) => Ok(Some(meta.len())),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e),
    }
}

fn inventory(repo: &Repo) -> io::Result<(u128, Vec<Candidate>)> {
    let mut total = 0u128;
    let mut choices = Vec::new();
    for digest in repo.object_names()? {
        let Some(len) = size(&repo.object_path(&digest))? else {
            continue;
        };
        total += u128::from(len);
        let Some(_use) = repo.try_object_use(&digest)? else {
            continue;
        };
        let Some(_meta) = repo.try_object_meta(&digest)? else {
            continue;
        };
        let live = repo.protection(&digest)?;
        if !live.protected {
            choices.push(Candidate {
                at: repo.access_time(&digest)?,
                digest,
                aliases: live.aliases,
                len,
            });
        }
    }
    choices.sort_unstable_by(|a, b| (a.at, &a.digest).cmp(&(b.at, &b.digest)));
    Ok((total, choices))
}

fn abandoned(stage: &Path) -> io::Result<()> {
    if size(&stage.join("body"))?.is_none() {
        return Ok(());
    }
    let lease = match OpenOptions::new()
        .read(true)
        .write(true)
        .open(stage.join("lease"))
    {
        Ok(file) => file,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e),
    };
    if let Some(_lease) = try_exclusive(lease)? {
        remove_stage(stage)?;
    }
    Ok(())
}

pub fn collect(repo: &Repo, max: u64, review: bool) -> io::Result<()> {
    let budget = u128::from(max);
    let (mut total, mut choices) = inventory(repo)?;
    let stages = repo.stages()?;
    if review {
        let mut keep = 0;
        for candidate in &choices {
            if total <= budget {
                break;
            }
            keep += 1;
            total = total.saturating_sub(u128::from(candidate.len));
        }
        choices.truncate(keep);
        {
            let mut out = io::stdout().lock();
            for candidate in &choices {
                let mut keys: Vec<_> = candidate.aliases.iter().collect();
                keys.sort_unstable();
                for key in keys {
                    writeln!(out, "CANDIDATE {key}")?;
                }
            }
            writeln!(out, "READY")?;
            out.flush()?;
        }
        let mut line = String::new();
        if io::stdin().read_line(&mut line)? == 0 || line.trim_end_matches(['\n', '\r']) != "apply"
        {
            return Ok(());
        }
    }

    let Some(_collector) = repo.gc_lock()? else {
        return Ok(());
    };
    // In review mode the frozen list is the scope of approval. Normal GC can
    // additionally discover uploads abandoned since its first inventory pass.
    let stages = if review { stages } else { repo.stages()? };
    for path in stages {
        abandoned(&path)?;
    }

    total = 0;
    for digest in repo.object_names()? {
        if let Some(len) = size(&repo.object_path(&digest))? {
            total += u128::from(len);
        }
    }
    let mut changed = false;
    for candidate in choices {
        if total <= budget {
            break;
        }
        let Some(_use) = repo.try_object_use(&candidate.digest)? else {
            continue;
        };
        let Some(_meta) = repo.try_object_meta(&candidate.digest)? else {
            continue;
        };
        if repo.protection(&candidate.digest)?.protected
            || repo.access_time(&candidate.digest)? != candidate.at
        {
            continue;
        }
        let path = repo.object_path(&candidate.digest);
        let Some(len) = size(&path)? else {
            continue;
        };
        fs::remove_file(path)?;
        total = total.saturating_sub(u128::from(len));
        changed = true;
    }
    if changed {
        repo.sync_objects()?;
    }
    Ok(())
}
