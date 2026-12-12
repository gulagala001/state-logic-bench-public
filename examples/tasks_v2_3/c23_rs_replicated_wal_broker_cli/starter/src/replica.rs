use crate::{Result, spool::Row};
use std::{
    io::{BufRead, BufReader, Write},
    net::TcpStream,
    time::Duration,
};

pub struct Replica<'a> {
    pub endpoint: &'a str,
    pub topic: &'a str,
    pub partition: u32,
    pub epoch: u64,
}

impl Replica<'_> {
    fn request(&self, request: &str) -> Result<String> {
        let mut connection = TcpStream::connect(self.endpoint)?;
        let timeout = Some(Duration::from_secs(2));
        connection.set_read_timeout(timeout)?;
        connection.set_write_timeout(timeout)?;
        writeln!(connection, "{request}")?;
        let mut reply = String::new();
        if BufReader::new(connection).read_line(&mut reply)? == 0 {
            return Err("replica disconnected without a reply".into());
        }
        Ok(reply.trim_end().to_owned())
    }

    pub fn sync(&self, rows: &[Row]) -> Result<()> {
        let (topic, partition, epoch) = (self.topic, self.partition, self.epoch);
        let reply = self.request(&format!("FENCE {topic} {partition} {epoch}"))?;
        if reply != "OK" {
            return Err(format!("replica fence: {reply}").into());
        }
        let state = self.request(&format!("STATE {topic} {partition}"))?;
        let next = state
            .split_whitespace()
            .nth(2)
            .ok_or("invalid replica state")?
            .parse::<u64>()?;
        for row in rows.iter().filter(|row| row.offset >= next) {
            let reply = self.request(&format!(
                "PUT {topic} {partition} {epoch} {} {} {}",
                row.offset, row.id, row.hex
            ))?;
            if reply != "OK" {
                return Err(format!("replica append: {reply}").into());
            }
        }
        Ok(())
    }
}
