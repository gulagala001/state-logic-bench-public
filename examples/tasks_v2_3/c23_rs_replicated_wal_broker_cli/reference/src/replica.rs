//! One independent request/reply per TCP connection, with bounded I/O.
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::Duration;

use crate::Result;
use crate::codec::{MAX_RECORD_BYTES, Record, hex, unhex};

const TIMEOUT: Duration = Duration::from_secs(3);
const MAX_REPLY_BYTES: u64 = (2 * MAX_RECORD_BYTES + 64) as u64;

pub struct Replica<'a> {
    pub endpoint: &'a str,
    pub topic: &'a str,
    pub partition: u32,
    pub epoch: u64,
}

impl Replica<'_> {
    fn request(&self, verb: &str, rest: &str) -> Result<String> {
        self.exchange(&format!("{verb} {} {}{rest}\n", self.topic, self.partition))
            .map_err(|error| format!("replica {verb} at {}: {error}", self.endpoint).into())
    }

    fn exchange(&self, request: &str) -> Result<String> {
        let mut last_error = None;
        let mut connected = None;
        for address in self.endpoint.to_socket_addrs()? {
            match TcpStream::connect_timeout(&address, TIMEOUT) {
                Ok(stream) => {
                    connected = Some(stream);
                    break;
                }
                Err(error) => last_error = Some(error),
            }
        }
        let mut stream = connected.ok_or_else(|| {
            last_error.map_or_else(
                || "hostname resolved to no addresses".into(),
                |e| e.to_string(),
            )
        })?;
        stream.set_read_timeout(Some(TIMEOUT))?;
        stream.set_write_timeout(Some(TIMEOUT))?;
        stream.write_all(request.as_bytes())?;

        let mut reply = Vec::new();
        BufReader::new(stream)
            .take(MAX_REPLY_BYTES)
            .read_until(b'\n', &mut reply)?;
        if reply.last() != Some(&b'\n') || !reply.is_ascii() {
            return Err("missing, oversized, incomplete, or non-ASCII reply".into());
        }
        Ok(String::from_utf8(reply)?)
    }

    pub fn fence(&self) -> Result<()> {
        let reply = self.request("FENCE", &format!(" {}", self.epoch))?;
        match reply
            .split_ascii_whitespace()
            .collect::<Vec<_>>()
            .as_slice()
        {
            ["OK"] => Ok(()),
            ["STALE"] => Err(format!("replica refused stale writer epoch {}", self.epoch).into()),
            _ => Err("unexpected FENCE reply".into()),
        }
    }

    pub fn state(&self) -> Result<u64> {
        let reply = self.request("STATE", "")?;
        let mut fields = reply.split_ascii_whitespace();
        match (fields.next(), fields.next(), fields.next(), fields.next()) {
            (Some("STATE"), Some(epoch), Some(next), None) => {
                let current = epoch.parse::<u64>()?;
                if current != self.epoch {
                    return Err(format!(
                        "replica fenced epoch is {current}, not writer epoch {}",
                        self.epoch
                    )
                    .into());
                }
                Ok(next.parse()?)
            }
            _ => Err("unexpected STATE reply".into()),
        }
    }

    pub fn get(&self, offset: u64) -> Result<Record> {
        let reply = self.request("GET", &format!(" {offset}"))?;
        let mut fields = reply.split_ascii_whitespace();
        match (fields.next(), fields.next(), fields.next(), fields.next()) {
            (Some("RECORD"), Some(id), Some(body), None) => Record::new(id.into(), unhex(body)?),
            (Some("MISSING"), None, None, None) => {
                Err(format!("replica is missing expected offset {offset}").into())
            }
            _ => Err("unexpected GET reply".into()),
        }
    }

    pub fn put(&self, offset: u64, record: &Record) -> Result<()> {
        let reply = self.request(
            "PUT",
            &format!(
                " {} {offset} {} {}",
                self.epoch,
                record.id,
                hex(record.body.as_bytes())
            ),
        )?;
        match reply
            .split_ascii_whitespace()
            .collect::<Vec<_>>()
            .as_slice()
        {
            ["OK"] => Ok(()),
            ["STALE"] => Err(format!("replica rejected stale writer epoch {}", self.epoch).into()),
            ["CONFLICT"] => Err(format!("replica conflict at offset {offset}").into()),
            _ => Err("unexpected PUT reply".into()),
        }
    }
}
