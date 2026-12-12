mod apply;
mod journal;
mod lock;
mod manifest;

use std::{env, io, path::Path};

const USAGE: &str = "usage: patchtx --root DIR --state DIR {init|status|verify|apply --tx ID --manifest PATH|rollback --tx ID}";

fn run() -> io::Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let [r, root, s, state, cmd, tail @ ..] = args.as_slice() else {
        return Err(io::Error::other(USAGE));
    };
    if r != "--root" || s != "--state" {
        return Err(io::Error::other(USAGE));
    }
    let (root, state) = (Path::new(root), Path::new(state));
    match (cmd.to_str(), tail) {
        (Some("init"), []) => apply::init(root, state),
        (Some("status"), []) => apply::status(root, state),
        (Some("verify"), []) => apply::verify(root, state),
        (Some("apply"), [tx, id, manifest, path]) if tx == "--tx" && manifest == "--manifest" => {
            apply::apply(root, state, manifest::identifier(id)?, Path::new(path))
        }
        (Some("rollback"), [tx, id]) if tx == "--tx" => {
            apply::rollback(root, state, manifest::identifier(id)?)
        }
        _ => Err(io::Error::other(USAGE)),
    }
}

fn main() {
    if let Err(err) = run() {
        eprintln!("patchtx: {err}");
        std::process::exit(1);
    }
}
