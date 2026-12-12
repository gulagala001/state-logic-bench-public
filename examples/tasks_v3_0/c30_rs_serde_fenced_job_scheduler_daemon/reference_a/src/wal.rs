use std::fs::{self, File, OpenOptions};
use std::io::{self, BufReader, Read, Write};
use std::path::Path;

use crate::state::{Error, Event, Result, State};

// Each frame is magic, little-endian body length, CRC32 of the body, then JSON.
const MAGIC: [u8; 4] = *b"JSW1";
const HEADER_SIZE: usize = 12;
const MAX_RECORD: usize = 32 * 1024 * 1024;

pub struct Store {
    file: File,
    poisoned: bool,
    pub state: State,
}

impl Store {
    pub fn open(dir: &Path) -> io::Result<Self> {
        fs::create_dir_all(dir)?;
        let mut file = OpenOptions::new()
            .read(true)
            .append(true)
            .create(true)
            .open(dir.join("scheduler.wal"))?;
        // Make the new directory entry durable before accepting requests.
        File::open(dir)?.sync_all()?;
        let physical_len = file.metadata()?.len();
        let mut state = State::default();
        let mut valid_len = 0;
        {
            let mut reader = BufReader::new(&mut file);
            while valid_len < physical_len {
                let mut header = [0; HEADER_SIZE];
                if !read_frame_part(&mut reader, &mut header)? || header[..4] != MAGIC {
                    break;
                }
                let body_len = u32::from_le_bytes(header[4..8].try_into().unwrap()) as usize;
                let crc = u32::from_le_bytes(header[8..12].try_into().unwrap());
                if body_len == 0
                    || body_len > MAX_RECORD
                    || HEADER_SIZE as u64 + body_len as u64 > physical_len - valid_len
                {
                    break;
                }
                let mut body = vec![0; body_len];
                if !read_frame_part(&mut reader, &mut body)? || crc32fast::hash(&body) != crc {
                    break;
                }
                let Ok(event) = serde_json::from_slice(&body) else {
                    break;
                };
                // Replay uses the recorded transition time, not the time of restart.
                state.validate(&event).map_err(|err| {
                    io::Error::new(
                        io::ErrorKind::InvalidData,
                        format!("invalid WAL transition at byte {valid_len}: {}", err.1),
                    )
                })?;
                state.apply(event);
                valid_len += HEADER_SIZE as u64 + body_len as u64;
            }
        }
        if valid_len != physical_len {
            eprintln!("truncating incomplete WAL suffix at byte {valid_len}");
            file.set_len(valid_len)?;
            file.sync_data()?;
        }
        Ok(Self {
            file,
            poisoned: false,
            state,
        })
    }

    pub fn ready(&self) -> Result<()> {
        if self.poisoned {
            Err(Error(503, "WAL is unavailable; restart required"))
        } else {
            Ok(())
        }
    }

    pub fn record(&mut self, event: Event) -> Result<()> {
        self.ready()?;
        self.state.validate(&event)?;
        let body = serde_json::to_vec(&event).map_err(|_| Error(500, "cannot encode WAL event"))?;
        if body.len() > MAX_RECORD {
            return Err(Error(413, "WAL record too large"));
        }
        let mut header = [0; HEADER_SIZE];
        header[..4].copy_from_slice(&MAGIC);
        header[4..8].copy_from_slice(&(body.len() as u32).to_le_bytes());
        header[8..12].copy_from_slice(&crc32fast::hash(&body).to_le_bytes());
        if let Err(err) = self
            .file
            .write_all(&header)
            .and_then(|()| self.file.write_all(&body))
            .and_then(|()| self.file.sync_data())
        {
            // A partial or uncertain append must never be followed by another append
            // in this process. Recovery will distinguish complete frames from a torn tail.
            self.poisoned = true;
            eprintln!("WAL write failed: {err}");
            return Err(Error(503, "cannot durably record transition"));
        }
        self.state.apply(event);
        Ok(())
    }
}

fn read_frame_part(reader: &mut impl Read, buf: &mut [u8]) -> io::Result<bool> {
    match reader.read_exact(buf) {
        Ok(()) => Ok(true),
        Err(err) if err.kind() == io::ErrorKind::UnexpectedEof => Ok(false),
        Err(err) => Err(err),
    }
}
