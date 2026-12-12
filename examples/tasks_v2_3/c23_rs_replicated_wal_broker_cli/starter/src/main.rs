mod replica;
mod spool;

use std::{env, path::PathBuf, process::ExitCode};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

const USAGE: &str = "usage: replicated-wal --dir DIR --replica HOST:PORT --epoch N \
                     [--segment-bytes BYTES] append|read|verify|sync TOPIC PARTITION [ARGS]";

fn token(value: &str) -> Result<()> {
    if value.is_empty()
        || !value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        return Err("expected a nonempty topic or ID using letters, digits, _ or -".into());
    }
    Ok(())
}

fn hex(body: &str) -> String {
    if body.is_empty() {
        return "-".to_owned();
    }
    body.bytes().map(|b| format!("{b:02x}")).collect()
}

fn run() -> Result<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    let mut rest = args.as_slice();
    let [
        dir_flag,
        dir,
        replica_flag,
        endpoint,
        epoch_flag,
        epoch,
        tail @ ..,
    ] = rest
    else {
        return Err(USAGE.into());
    };
    if dir_flag != "--dir" || replica_flag != "--replica" || epoch_flag != "--epoch" {
        return Err(USAGE.into());
    }
    let epoch = epoch.parse::<u64>()?;
    if epoch == 0 {
        return Err("writer epoch must be positive".into());
    }
    rest = tail;
    let mut segment_bytes = 4096;
    if let [flag, bytes, tail @ ..] = rest {
        if flag == "--segment-bytes" {
            segment_bytes = bytes.parse::<u64>()?;
            if segment_bytes == 0 {
                return Err("segment size must be positive".into());
            }
            rest = tail;
        }
    }
    let [command, topic, partition, operands @ ..] = rest else {
        return Err(USAGE.into());
    };
    token(topic)?;
    let partition = partition.parse::<u32>()?;
    let spool = spool::Spool::new(PathBuf::from(dir), topic, partition, segment_bytes);
    let backup = replica::Replica {
        endpoint,
        topic,
        partition,
        epoch,
    };
    match (command.as_str(), operands) {
        ("append", [id, body]) => {
            token(id)?;
            let offset = spool.append(id, &hex(body))?;
            backup.sync(&spool.read()?)?;
            println!("{offset}");
        }
        ("read", [offset]) => {
            let offset = offset.parse::<u64>()?;
            for row in spool.read()?.into_iter().filter(|row| row.offset >= offset) {
                println!("{} {} {}", row.offset, row.id, row.hex);
            }
        }
        ("verify", []) => {
            spool.read()?;
        }
        ("sync", []) => backup.sync(&spool.read()?)?,
        _ => return Err(USAGE.into()),
    }
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("replicated-wal: {error}");
            ExitCode::FAILURE
        }
    }
}
