mod broker;
mod codec;
mod disk;
mod replica;

use std::env;
use std::ffi::OsStr;
use std::path::Path;
use std::process::ExitCode;

use broker::Broker;
use codec::{Record, valid_token};
use disk::Partition;
use replica::Replica;

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

const USAGE: &str = "usage: replicated-wal --dir DIR --replica HOST:PORT --epoch N \
                     [--segment-bytes BYTES] {append TOPIC PARTITION ID BODY | \
                     read TOPIC PARTITION OFFSET | verify TOPIC PARTITION | sync TOPIC PARTITION}";

fn text<'a>(value: &'a OsStr, name: &str) -> Result<&'a str> {
    value
        .to_str()
        .ok_or_else(|| format!("{name} must be valid UTF-8").into())
}

fn number<T: std::str::FromStr>(value: &OsStr, name: &str) -> Result<T> {
    let value = text(value, name)?;
    if !value.is_empty()
        && value.bytes().all(|byte| byte.is_ascii_digit())
        && let Ok(parsed) = value.parse()
    {
        return Ok(parsed);
    }
    Err(format!("invalid {name}: {value:?}").into())
}

fn run() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let [
        dir_flag,
        dir,
        replica_flag,
        endpoint,
        epoch_flag,
        epoch,
        tail @ ..,
    ] = args.as_slice()
    else {
        return Err(USAGE.into());
    };
    if dir_flag != "--dir" || replica_flag != "--replica" || epoch_flag != "--epoch" {
        return Err(USAGE.into());
    }
    if dir.is_empty() {
        return Err("--dir requires a nonempty path".into());
    }
    let endpoint = text(endpoint, "replica address")?;
    match endpoint.rsplit_once(':') {
        Some((host, port))
            if !host.is_empty() && number::<u16>(OsStr::new(port), "port").is_ok() => {}
        _ => return Err("--replica requires HOST:PORT".into()),
    }
    let epoch = number::<u64>(epoch, "epoch")?;
    if epoch == 0 {
        return Err("epoch must be positive".into());
    }
    let mut rest = tail;
    let mut segment_bytes = 4096;
    if let [flag, target, tail @ ..] = rest
        && flag == "--segment-bytes"
    {
        segment_bytes = number(target, "segment size")?;
        if segment_bytes == 0 {
            return Err("segment size must be positive".into());
        }
        rest = tail;
    }
    let [command, topic, partition, operands @ ..] = rest else {
        return Err(USAGE.into());
    };
    let topic = text(topic, "topic")?;
    if !valid_token(topic) {
        return Err("topic must contain only ASCII letters, digits, '_' or '-'".into());
    }
    let partition = number::<u32>(partition, "partition")?;
    let broker = Broker {
        partition: Partition::new(Path::new(dir), topic, partition, segment_bytes),
        replica: Replica {
            endpoint,
            topic,
            partition,
            epoch,
        },
    };
    match (text(command, "command")?, operands) {
        ("append", [id, body]) => broker.append(Record::new(
            text(id, "ID")?.into(),
            text(body, "body")?.into(),
        )?),
        ("read", [offset]) => broker.read(number(offset, "offset")?),
        ("verify", []) => broker.verify(),
        ("sync", []) => broker.sync(),
        _ => Err(USAGE.into()),
    }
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
