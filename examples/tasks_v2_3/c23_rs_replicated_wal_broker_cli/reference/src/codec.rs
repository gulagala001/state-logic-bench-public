//! Private, versioned framing shared by the WAL and its one-record recovery slot.
use std::io::{self, Read, Seek, SeekFrom};

use crate::Result;

pub const MAX_RECORD_BYTES: usize = 8 * 1024 * 1024;
pub const MAGIC: [u8; 4] = *b"RWL1";
const HEADER_BYTES: usize = 20;
const CHECKSUM_BYTES: usize = 4;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Record {
    pub id: String,
    pub body: String,
}

impl Record {
    pub fn new(id: String, body: String) -> Result<Self> {
        if !valid_token(&id) {
            return Err("ID must contain only ASCII letters, digits, '_' or '-'".into());
        }
        if id.len().saturating_add(body.len()) > MAX_RECORD_BYTES {
            return Err("record too large".into());
        }
        Ok(Self { id, body })
    }
}

pub fn valid_token(value: &str) -> bool {
    !value.is_empty()
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
}

const fn crc_table() -> [u32; 256] {
    let mut table = [0; 256];
    let mut index = 0;
    while index < 256 {
        let mut crc = index as u32;
        let mut bit = 0;
        while bit < 8 {
            crc = (crc >> 1) ^ if crc & 1 == 0 { 0 } else { 0xedb8_8320 };
            bit += 1;
        }
        table[index] = crc;
        index += 1;
    }
    table
}

pub fn crc32(bytes: &[u8]) -> u32 {
    const TABLE: [u32; 256] = crc_table();
    let mut crc = !0u32;
    for &byte in bytes {
        crc = TABLE[((crc as u8) ^ byte) as usize] ^ (crc >> 8);
    }
    !crc
}

pub fn encode_frame(offset: u64, record: &Record) -> Vec<u8> {
    let payload_size = record.id.len() + record.body.len();
    let mut frame = Vec::with_capacity(HEADER_BYTES + payload_size + CHECKSUM_BYTES);
    frame.extend_from_slice(&MAGIC);
    frame.extend_from_slice(&(payload_size as u32).to_le_bytes());
    frame.extend_from_slice(&offset.to_le_bytes());
    frame.extend_from_slice(&(record.id.len() as u32).to_le_bytes());
    frame.extend_from_slice(record.id.as_bytes());
    frame.extend_from_slice(record.body.as_bytes());
    frame.extend_from_slice(&crc32(&frame).to_le_bytes());
    frame
}

pub struct Frame {
    pub offset: u64,
    pub record: Record,
    pub size: u64,
}

/// `Ok(None)` denotes malformed or torn bytes. Actual I/O failures are not damage
/// evidence and must never cause truncation.
pub fn read_frame(
    input: &mut (impl Read + Seek),
    start: u64,
    end: u64,
) -> io::Result<Option<Frame>> {
    let available = end.saturating_sub(start);
    if available < (HEADER_BYTES + CHECKSUM_BYTES) as u64 {
        return Ok(None);
    }
    input.seek(SeekFrom::Start(start))?;
    let mut header = [0; HEADER_BYTES];
    if !read_complete(input, &mut header)? || header[..4] != MAGIC {
        return Ok(None);
    }
    let length = u32::from_le_bytes(header[4..8].try_into().unwrap()) as usize;
    let offset = u64::from_le_bytes(header[8..16].try_into().unwrap());
    let id_length = u32::from_le_bytes(header[16..20].try_into().unwrap()) as usize;
    let size = (HEADER_BYTES + length + CHECKSUM_BYTES) as u64;
    if length > MAX_RECORD_BYTES || id_length == 0 || id_length > length || size > available {
        return Ok(None);
    }
    let mut bytes = vec![0; HEADER_BYTES + length];
    bytes[..HEADER_BYTES].copy_from_slice(&header);
    let mut checksum = [0; CHECKSUM_BYTES];
    if !read_complete(input, &mut bytes[HEADER_BYTES..])?
        || !read_complete(input, &mut checksum)?
        || crc32(&bytes) != u32::from_le_bytes(checksum)
    {
        return Ok(None);
    }
    let payload = &bytes[HEADER_BYTES..];
    let Ok(id) = std::str::from_utf8(&payload[..id_length]) else {
        return Ok(None);
    };
    let Ok(body) = std::str::from_utf8(&payload[id_length..]) else {
        return Ok(None);
    };
    if !valid_token(id) {
        return Ok(None);
    }
    Ok(Some(Frame {
        offset,
        record: Record {
            id: id.into(),
            body: body.into(),
        },
        size,
    }))
}

fn read_complete(reader: &mut impl Read, bytes: &mut [u8]) -> io::Result<bool> {
    match reader.read_exact(bytes) {
        Ok(()) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::UnexpectedEof => Ok(false),
        Err(error) => Err(error),
    }
}

pub fn hex(bytes: &[u8]) -> String {
    if bytes.is_empty() {
        return "-".into();
    }
    const ALPHABET: &[u8; 16] = b"0123456789abcdef";
    let mut output = String::with_capacity(bytes.len() * 2);
    for &byte in bytes {
        output.push(ALPHABET[(byte >> 4) as usize] as char);
        output.push(ALPHABET[(byte & 15) as usize] as char);
    }
    output
}

pub fn unhex(value: &str) -> Result<String> {
    if value == "-" {
        return Ok(String::new());
    }
    if value.is_empty() || !value.len().is_multiple_of(2) || value.len() / 2 > MAX_RECORD_BYTES {
        return Err("invalid replica body length".into());
    }
    fn digit(byte: u8) -> Result<u8> {
        match byte {
            b'0'..=b'9' => Ok(byte - b'0'),
            b'a'..=b'f' => Ok(byte - b'a' + 10),
            _ => Err("invalid lowercase hexadecimal body from replica".into()),
        }
    }
    let mut output = Vec::with_capacity(value.len() / 2);
    for pair in value.as_bytes().as_chunks::<2>().0 {
        output.push(digit(pair[0])? * 16 + digit(pair[1])?);
    }
    Ok(String::from_utf8(output)?)
}
