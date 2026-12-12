use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};

use serde::{Serialize, de::DeserializeOwned};

const MAGIC: &[u8; 8] = b"JOBSNAP1";
const HEADER_LEN: usize = 8 + 8 + 4;

pub struct Snapshot {
    directory: File,
    current: PathBuf,
    temporary: PathBuf,
}

pub struct WriteFailure {
    pub error: io::Error,
    // Rename already happened; continuing on the old in-memory image would
    // fork the history if the renamed image survives the crash.
    pub installed: bool,
}

impl Snapshot {
    pub fn open<T: Default + Serialize + DeserializeOwned>(path: &Path) -> io::Result<(Self, T)> {
        fs::create_dir_all(path)?;
        let store = Self {
            directory: File::open(path)?,
            current: path.join("jobs.snapshot"),
            temporary: path.join("jobs.snapshot.tmp"),
        };
        let state = match File::open(&store.current) {
            Ok(file) => Self::read_image(file)?,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                let empty = T::default();
                store.install(&empty).map_err(|failure| failure.error)?;
                empty
            }
            Err(error) => return Err(error),
        };
        // A temp file left by a killed writer is never a committed image.
        Ok((store, state))
    }

    fn read_image<T: DeserializeOwned>(mut file: File) -> io::Result<T> {
        let size = file.metadata()?.len();
        let mut header = [0; HEADER_LEN];
        file.read_exact(&mut header)?;
        if &header[..8] != MAGIC {
            return Err(invalid("unrecognized scheduler snapshot"));
        }
        let length = u64::from_le_bytes(header[8..16].try_into().unwrap());
        let crc = u32::from_le_bytes(header[16..20].try_into().unwrap());
        if length != size - HEADER_LEN as u64 {
            return Err(invalid("scheduler snapshot length mismatch"));
        }

        // The rename installs one complete image. A torn write may leave a
        // temporary file, but trailing bytes aren't valid committed data.
        let mut bytes = Vec::new();
        file.take(length).read_to_end(&mut bytes)?;
        if bytes.len() as u64 != length || crc32fast::hash(&bytes) != crc {
            return Err(invalid("scheduler snapshot checksum mismatch"));
        }
        serde_json::from_slice(&bytes).map_err(io::Error::from)
    }

    pub fn install<T: Serialize>(&self, state: &T) -> Result<(), WriteFailure> {
        let not_installed = |error| WriteFailure {
            error,
            installed: false,
        };
        let bytes = serde_json::to_vec(state)
            .map_err(io::Error::from)
            .map_err(not_installed)?;
        {
            let mut file = File::create(&self.temporary).map_err(not_installed)?;
            file.write_all(MAGIC).map_err(not_installed)?;
            file.write_all(&(bytes.len() as u64).to_le_bytes())
                .map_err(not_installed)?;
            file.write_all(&crc32fast::hash(&bytes).to_le_bytes())
                .map_err(not_installed)?;
            file.write_all(&bytes).map_err(not_installed)?;
            file.sync_all().map_err(not_installed)?;
        }
        fs::rename(&self.temporary, &self.current).map_err(not_installed)?;
        self.directory.sync_all().map_err(|error| WriteFailure {
            error,
            installed: true,
        })
    }
}

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}
