//! Coordinate a local writer generation with the fenced remote log. Network
//! operations occur between, never inside, partition transactions.
use std::io::{self, Write};

use crate::Result;
use crate::codec::{Record, hex};
use crate::disk::{Disk, Log, Partition};
use crate::replica::Replica;

pub struct Broker<'a> {
    pub partition: Partition,
    pub replica: Replica<'a>,
}

impl Broker<'_> {
    pub fn append(&self, record: Record) -> Result<()> {
        let (log, confirmed, offset) = {
            let mut disk = self.partition.lock()?;
            disk.claim(self.replica.epoch)?;
            let mut log = disk.inspect()?;
            let offset = disk.stage(&mut log, record)?;
            (log, disk.confirmed(), offset)
        };
        let _disk = self.reconcile(&log, confirmed, offset + 1)?;
        // Success is linearized while this epoch still owns publication.
        writeln!(io::stdout().lock(), "{offset}")?;
        Ok(())
    }

    pub fn sync(&self) -> Result<()> {
        let (log, confirmed, until) = {
            let mut disk = self.partition.lock()?;
            disk.claim(self.replica.epoch)?;
            let log = disk.inspect()?;
            let until = log.next();
            (log, disk.confirmed(), until)
        };
        self.reconcile(&log, confirmed, until)?;
        Ok(())
    }

    pub fn read(&self, offset: u64) -> Result<()> {
        let Some((log, confirmed)) = self.local_snapshot()? else {
            return Ok(());
        };
        let mut stdout = io::BufWriter::new(io::stdout().lock());
        for index in offset..confirmed {
            let record = &log.entry(index).unwrap().record;
            writeln!(
                stdout,
                "{index} {} {}",
                record.id,
                hex(record.body.as_bytes())
            )?;
        }
        stdout.flush()?;
        Ok(())
    }

    pub fn verify(&self) -> Result<()> {
        self.local_snapshot()?;
        Ok(())
    }

    fn local_snapshot(&self) -> Result<Option<(Log, u64)>> {
        if !self.partition.exists()? {
            return Ok(None);
        }
        let disk = self.partition.lock()?;
        Ok(Some((disk.inspect()?, disk.confirmed())))
    }

    fn writer_lock(&self) -> Result<Disk<'_>> {
        let disk = self.partition.lock()?;
        disk.require_epoch(self.replica.epoch)?;
        Ok(disk)
    }

    fn reconcile(&self, log: &Log, initially_confirmed: u64, until: u64) -> Result<Disk<'_>> {
        self.replica.fence()?;
        drop(self.writer_lock()?);
        let remote_next = self.replica.state()?;
        if remote_next < initially_confirmed {
            return Err(format!(
                "replica is missing confirmed history (next {remote_next}, local {initially_confirmed})"
            ).into());
        }

        let mut disk = self.writer_lock()?;
        while disk.confirmed() < until {
            let offset = disk.confirmed();
            let entry = log
                .entry(offset)
                .ok_or("pending record missing from snapshot")?;
            if offset < remote_next {
                // A lost reply is resolved by reading the actual accepted
                // bytes, not by assuming every offset below NEXT matches us.
                drop(disk);
                let received = self.replica.get(offset)?;
                disk = self.writer_lock()?;
                if received != entry.record {
                    return Err(format!("replica differs at local pending offset {offset}").into());
                }
            } else {
                disk.begin_put(offset, entry)?;
                drop(disk);
                self.replica.put(offset, &entry.record)?;
                disk = self.writer_lock()?;
            }
            disk.publish(offset, entry)?;
        }
        // A sibling may have installed this frontier and died immediately
        // after the metadata rename. Flush its directory entry before success.
        disk.sync_dir()?;
        Ok(disk)
    }
}
