use crate::scheduler::Queue;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::path::Path;

pub struct Journal(File);

impl Journal {
    pub fn open(dir: &Path) -> io::Result<(Self, Queue)> {
        fs::create_dir_all(dir)?;
        let path = dir.join("queue.frames");
        let mut state = Queue::default();
        match fs::read(&path) {
            Ok(bytes) => {
                let mut frames = bytes.as_slice();
                while !frames.is_empty() {
                    let (frame, rest) = decode(frames)?;
                    state = serde_json::from_slice(frame)?;
                    frames = rest;
                }
            }
            Err(err) if err.kind() == io::ErrorKind::NotFound => {}
            Err(err) => return Err(err),
        }
        let file = OpenOptions::new().create(true).append(true).open(path)?;
        Ok((Self(file), state))
    }

    pub fn record(&mut self, state: &Queue) -> io::Result<()> {
        let payload = serde_json::to_vec(state)?;
        let len = u32::try_from(payload.len()).map_err(|_| bad_frame())?;
        self.0.write_all(&len.to_le_bytes())?;
        self.0.write_all(&crc32fast::hash(&payload).to_le_bytes())?;
        self.0.write_all(&payload)?;
        self.0.sync_data()
    }
}

fn decode(bytes: &[u8]) -> io::Result<(&[u8], &[u8])> {
    let (head, body) = bytes.split_at_checked(8).ok_or_else(bad_frame)?;
    let len = u32::from_le_bytes(head[..4].try_into().unwrap()) as usize;
    let expected = u32::from_le_bytes(head[4..].try_into().unwrap());
    let (payload, rest) = body.split_at_checked(len).ok_or_else(bad_frame)?;
    if crc32fast::hash(payload) != expected {
        return Err(bad_frame());
    }
    Ok((payload, rest))
}

fn bad_frame() -> io::Error {
    io::Error::new(
        io::ErrorKind::InvalidData,
        "invalid scheduler journal frame",
    )
}
