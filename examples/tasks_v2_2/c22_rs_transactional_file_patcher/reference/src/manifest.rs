//! A manifest is UTF-8, one tab-separated operation per line:
//! create  TARGET  -         NEW_HASH  PAYLOAD
//! modify  TARGET  OLD_HASH  NEW_HASH  PAYLOAD
//! delete  TARGET  OLD_HASH  -         -
//! Paths use '/' and are relative to the root (target) or manifest's folder (payload).
//! Hashes are lowercase 16-digit hexadecimal FNV-1a-64 of the raw file bytes.
//! Transaction identity binds the exact manifest bytes, including payload checksums.

use std::{ffi::OsStr, io, path::Path};

pub fn identifier(value: &OsStr) -> io::Result<&str> {
    let value = value.to_str().unwrap_or("");
    if value.is_empty()
        || !value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        return Err(io::Error::other("invalid transaction identifier"));
    }
    Ok(value)
}

pub fn relative(path: &str) -> io::Result<()> {
    if path
        .split('/')
        .any(|part| part.is_empty() || part == "." || part == "..")
        || path.chars().any(char::is_control)
        || path.contains('\\')
    {
        return Err(io::Error::other(format!("invalid relative path {path:?}")));
    }
    Ok(())
}

pub fn checksum(text: &str) -> io::Result<u64> {
    if text.len() != 16
        || !text
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(io::Error::other(format!("invalid checksum {text:?}")));
    }
    u64::from_str_radix(text, 16).map_err(io::Error::other)
}

pub struct Change<'a> {
    pub path: &'a str,
    pub old: Option<u64>,
    pub new: Option<(u64, &'a Path)>,
}

pub fn parse(bytes: &[u8]) -> io::Result<Vec<Change<'_>>> {
    let text = std::str::from_utf8(bytes).map_err(io::Error::other)?;
    let mut changes = Vec::new();
    for (i, line) in text.lines().enumerate() {
        let fields: Vec<_> = line.split('\t').collect();
        let [op, target, old, new, payload] = fields.as_slice() else {
            return Err(io::Error::other(format!("bad manifest line {}", i + 1)));
        };
        relative(target)?;
        let old = match (*op, *old) {
            ("create", "-") => None,
            ("modify" | "delete", hash) => Some(checksum(hash)?),
            _ => return Err(io::Error::other(format!("bad operation on line {}", i + 1))),
        };
        let new = match (*op, *new, *payload) {
            ("delete", "-", "-") => None,
            ("create" | "modify", hash, path) => {
                relative(path)?;
                Some((checksum(hash)?, Path::new(path)))
            }
            _ => return Err(io::Error::other(format!("bad payload on line {}", i + 1))),
        };
        changes.push(Change {
            path: target,
            old,
            new,
        });
    }
    if changes.is_empty() {
        return Err(io::Error::other("empty manifest"));
    }
    Ok(changes)
}
