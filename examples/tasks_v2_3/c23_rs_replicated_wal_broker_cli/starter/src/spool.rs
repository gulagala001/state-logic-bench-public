use crate::Result;
use std::{
    fs::{self, OpenOptions},
    io::Write,
    path::PathBuf,
};

pub struct Row {
    pub offset: u64,
    pub id: String,
    pub hex: String,
}

pub struct Spool {
    dir: PathBuf,
    segment_bytes: u64,
}

impl Spool {
    pub fn new(root: PathBuf, topic: &str, partition: u32, segment_bytes: u64) -> Self {
        Self {
            dir: root.join(topic).join(partition.to_string()),
            segment_bytes,
        }
    }

    fn segments(&self) -> Result<Vec<PathBuf>> {
        let entries = match fs::read_dir(&self.dir) {
            Ok(entries) => entries,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
            Err(error) => return Err(error.into()),
        };
        let mut paths = Vec::new();
        for entry in entries {
            let path = entry?.path();
            if path.extension().is_some_and(|ext| ext == "wal") {
                paths.push(path);
            }
        }
        paths.sort();
        Ok(paths)
    }

    pub fn read(&self) -> Result<Vec<Row>> {
        let mut rows = Vec::new();
        for path in self.segments()? {
            for line in fs::read_to_string(path)?.lines() {
                let mut fields = line.split(' ');
                let offset = fields.next().ok_or("missing offset")?.parse()?;
                let id = fields.next().ok_or("missing event ID")?.to_owned();
                let hex = fields.next().ok_or("missing body")?.to_owned();
                rows.push(Row { offset, id, hex });
            }
        }
        Ok(rows)
    }

    pub fn append(&self, id: &str, hex: &str) -> Result<u64> {
        fs::create_dir_all(&self.dir)?;
        let offset = self.read()?.len() as u64;
        let line = format!("{offset} {id} {hex}\n");
        let mut segment = self.dir.join(format!("{offset:020}.wal"));
        if let Some(last) = self.segments()?.pop() {
            let size = last.metadata()?.len();
            if size == 0 || size + line.len() as u64 <= self.segment_bytes {
                segment = last;
            }
        }
        OpenOptions::new()
            .append(true)
            .create(true)
            .open(segment)?
            .write_all(line.as_bytes())?;
        Ok(offset)
    }
}
