use std::collections::BTreeMap;
use std::io::{self, BufRead, Read, Write};

pub const DIGEST: &str = "X-Artifact-Sha256";

pub fn valid_key(key: &str) -> bool {
    (1..=128).contains(&key.len())
        && key
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

pub fn valid_digest(digest: &str) -> bool {
    digest.len() == 64
        && digest
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

pub struct Head {
    pub line: String,
    fields: BTreeMap<String, String>,
}

impl Head {
    pub fn digest(&self) -> Option<&str> {
        self.fields
            .get("x-artifact-sha256")
            .map(String::as_str)
            .filter(|s| valid_digest(s))
    }

    pub fn length(&self) -> Option<u64> {
        let length = self.fields.get("content-length")?;
        if length.is_empty() || !length.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        length.parse().ok()
    }
}

pub fn read_head(input: &mut impl BufRead) -> io::Result<Head> {
    fn line(input: &mut impl BufRead, budget: &mut usize) -> io::Result<String> {
        let mut line = String::new();
        let n = input.take(*budget as u64).read_line(&mut line)?;
        *budget -= n;
        if !line.ends_with('\n') {
            return Err(invalid("incomplete HTTP headers"));
        }
        Ok(line.trim_end_matches(['\r', '\n']).to_string())
    }

    let mut budget = 32 * 1024;
    let first = line(input, &mut budget)?;
    let mut fields = BTreeMap::new();
    loop {
        let header = line(input, &mut budget)?;
        if header.is_empty() {
            break;
        }
        let (name, value) = header
            .split_once(':')
            .ok_or_else(|| invalid("malformed header"))?;
        let name = name.to_ascii_lowercase();
        if name == "transfer-encoding" {
            return Err(invalid("only fixed-length bodies are supported"));
        }
        if (name == "content-length" || name == "x-artifact-sha256") && fields.contains_key(&name) {
            return Err(invalid("ambiguous artifact headers"));
        }
        fields.insert(name, value.trim().to_owned());
    }
    Ok(Head {
        line: first,
        fields,
    })
}

pub fn reply(
    output: &mut impl Write,
    status: u16,
    length: u64,
    digest: Option<&str>,
) -> io::Result<()> {
    let label = match status {
        200 => "OK",
        201 => "Created",
        400 => "Bad Request",
        404 => "Not Found",
        405 => "Method Not Allowed",
        409 => "Conflict",
        422 => "Unprocessable Content",
        500 => "Internal Server Error",
        502 => "Bad Gateway",
        503 => "Service Unavailable",
        _ => "Error",
    };
    write!(
        output,
        "HTTP/1.1 {status} {label}\r\nConnection: close\r\nContent-Length: {length}\r\n"
    )?;
    if let Some(digest) = digest {
        write!(output, "{DIGEST}: {digest}\r\n")?;
    }
    output.write_all(b"\r\n")
}
