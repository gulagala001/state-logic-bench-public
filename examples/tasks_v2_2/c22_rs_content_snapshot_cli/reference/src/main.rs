mod lock;
mod snapshot;
mod store;

use std::{env, ffi::OsStr, io, path::Path, process::ExitCode};
use store::Store;

const USAGE: &str = "usage: content-snapshot --repo REPO init | snapshot ID SOURCE | restore ID DEST | forget ID | prune | verify";

fn snapshot_id(arg: &OsStr) -> io::Result<&str> {
    arg.to_str()
        .filter(|id| {
            !id.is_empty()
                && id
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
                && *id != "."
                && *id != ".."
        })
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "invalid snapshot ID"))
}

fn run() -> io::Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    if args.len() == 1 && args[0] == "--help" {
        println!("{USAGE}");
        return Ok(());
    }
    if let [flag, repo, command, rest @ ..] = args.as_slice() {
        if flag == "--repo" {
            let store = Store::new(Path::new(repo));
            return match (command.to_str(), rest) {
                (Some("init"), []) => store.init(),
                (Some("snapshot"), [id, source]) => {
                    store.snapshot(snapshot_id(id)?, Path::new(source))
                }
                (Some("restore"), [id, dest]) => store.restore(snapshot_id(id)?, Path::new(dest)),
                (Some("forget"), [id]) => store.forget(snapshot_id(id)?),
                (Some("prune"), []) => store.prune(),
                (Some("verify"), []) => store.verify(),
                _ => Err(io::Error::new(io::ErrorKind::InvalidInput, USAGE)),
            };
        }
    }
    Err(io::Error::new(io::ErrorKind::InvalidInput, USAGE))
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("content-snapshot: {error}");
            ExitCode::FAILURE
        }
    }
}
