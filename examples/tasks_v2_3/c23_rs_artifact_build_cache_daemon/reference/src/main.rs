mod gc;
mod http;
mod repo;
mod service;
mod sha256;

use std::io;
use std::path::PathBuf;
use std::process::ExitCode;

fn usage() -> io::Error {
    io::Error::new(
        io::ErrorKind::InvalidInput,
        "usage: artifact-cache --root DIR serve --listen HOST:PORT --remote URL\n       artifact-cache --root DIR gc MAX_BYTES [--review]",
    )
}

fn run() -> io::Result<()> {
    let mut args = std::env::args_os().skip(1);
    if args.next().as_deref() != Some("--root".as_ref()) {
        return Err(usage());
    }
    let repo = repo::Repo::new(PathBuf::from(args.next().ok_or_else(usage)?));
    let command = args.next().ok_or_else(usage)?;
    let rest: Vec<_> = args
        .map(|s| s.into_string().map_err(|_| usage()))
        .collect::<Result<_, _>>()?;
    let rest: Vec<_> = rest.iter().map(String::as_str).collect();
    match (command.to_str(), rest.as_slice()) {
        (
            Some("serve"),
            ["--listen", listen, "--remote", remote] | ["--remote", remote, "--listen", listen],
        ) => service::serve(repo, listen, remote),
        (Some("gc"), [bytes] | [bytes, "--review"]) => {
            if bytes.is_empty() || !bytes.bytes().all(|b| b.is_ascii_digit()) {
                return Err(usage());
            }
            let bytes = bytes.parse().map_err(|_| usage())?;
            gc::collect(&repo, bytes, rest.len() == 2)
        }
        _ => Err(usage()),
    }
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("artifact-cache: {e}");
            ExitCode::FAILURE
        }
    }
}
