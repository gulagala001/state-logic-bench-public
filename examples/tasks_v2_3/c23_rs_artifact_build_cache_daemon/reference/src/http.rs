//! The cache protocol uses one fixed-length exchange per HTTP connection.

use std::collections::BTreeMap;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::time::Duration;

const HEADER_LIMIT: usize = 32 * 1024;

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

pub fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

pub struct Head {
    pub first: String,
    fields: BTreeMap<String, String>,
}

impl Head {
    pub fn read(reader: &mut impl BufRead) -> io::Result<Self> {
        let mut remaining = HEADER_LIMIT;
        let mut line = Vec::new();
        let first = read_line(reader, &mut remaining, &mut line)?.to_owned();
        let mut fields = BTreeMap::new();
        loop {
            let s = read_line(reader, &mut remaining, &mut line)?;
            if s.is_empty() {
                return Ok(Self { first, fields });
            }
            let (name, value) = s
                .split_once(':')
                .ok_or_else(|| invalid("malformed header"))?;
            if name.is_empty()
                || !name
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&b))
                || value.bytes().any(|b| b.is_ascii_control() && b != b'\t')
            {
                return Err(invalid("malformed header"));
            }
            let name = name.to_ascii_lowercase();
            match name.as_str() {
                "content-length" | "x-artifact-sha256" | "expect" => {
                    let value = value.trim_matches([' ', '\t']).to_owned();
                    if fields.insert(name, value).is_some() {
                        return Err(invalid("duplicate framing or artifact header"));
                    }
                }
                "transfer-encoding" => return Err(invalid("transfer coding is not supported")),
                _ => {}
            }
        }
    }

    pub fn request(&self) -> io::Result<(&str, &str)> {
        let mut words = self.first.split(' ');
        match (words.next(), words.next(), words.next(), words.next()) {
            (Some(method), Some(path), Some("HTTP/1.1" | "HTTP/1.0"), None)
                if !method.is_empty() && path.starts_with('/') =>
            {
                Ok((method, path))
            }
            _ => Err(invalid("malformed request line")),
        }
    }

    fn status(&self) -> io::Result<u16> {
        let mut words = self.first.splitn(3, ' ');
        if !matches!(words.next(), Some("HTTP/1.1" | "HTTP/1.0")) {
            return Err(invalid("malformed response line"));
        }
        let code = words.next().ok_or_else(|| invalid("missing status"))?;
        if code.len() != 3 || !code.bytes().all(|b| b.is_ascii_digit()) {
            return Err(invalid("malformed status code"));
        }
        let code: u16 = code.parse().map_err(|_| invalid("malformed status code"))?;
        if !(100..=599).contains(&code) {
            return Err(invalid("invalid status code"));
        }
        Ok(code)
    }

    pub fn field(&self, name: &str) -> Option<&str> {
        self.fields.get(name).map(String::as_str)
    }

    pub fn length(&self) -> io::Result<u64> {
        let text = self
            .field("content-length")
            .ok_or_else(|| invalid("missing Content-Length"))?;
        if text.is_empty() || !text.bytes().all(|b| b.is_ascii_digit()) {
            return Err(invalid("invalid Content-Length"));
        }
        text.parse().map_err(|_| invalid("invalid Content-Length"))
    }

    pub fn digest(&self) -> io::Result<&str> {
        self.field("x-artifact-sha256")
            .filter(|s| valid_digest(s))
            .ok_or_else(|| invalid("invalid artifact digest"))
    }
}

fn read_line<'a>(
    reader: &mut impl BufRead,
    remaining: &mut usize,
    line: &'a mut Vec<u8>,
) -> io::Result<&'a str> {
    line.clear();
    let n = reader.take(*remaining as u64).read_until(b'\n', line)?;
    *remaining -= n;
    let bytes = line
        .strip_suffix(b"\r\n")
        .ok_or_else(|| invalid("incomplete or oversized headers"))?;
    std::str::from_utf8(bytes).map_err(|_| invalid("non-UTF8 headers"))
}

pub fn response(
    stream: &mut TcpStream,
    status: u16,
    digest: Option<&str>,
    len: u64,
) -> io::Result<()> {
    let reason = match status {
        200 => "OK",
        201 => "Created",
        204 => "No Content",
        400 => "Bad Request",
        404 => "Not Found",
        405 => "Method Not Allowed",
        409 => "Conflict",
        417 => "Expectation Failed",
        422 => "Unprocessable Content",
        500 => "Internal Server Error",
        502 => "Bad Gateway",
        503 => "Service Unavailable",
        _ => "Error",
    };
    write!(
        stream,
        "HTTP/1.1 {status} {reason}\r\nConnection: close\r\nContent-Length: {len}\r\n"
    )?;
    if let Some(digest) = digest {
        write!(
            stream,
            "X-Artifact-Sha256: {digest}\r\nContent-Type: application/octet-stream\r\n"
        )?;
    }
    stream.write_all(b"\r\n")
}

#[derive(Clone)]
pub struct Remote {
    host: String,
    addrs: Vec<SocketAddr>,
}

pub struct Reply {
    pub status: u16,
    pub head: Head,
    pub body: BufReader<TcpStream>,
}

impl Remote {
    pub fn parse(url: &str) -> io::Result<Self> {
        let host = url
            .strip_prefix("http://")
            .ok_or_else(|| invalid("remote must use http://"))?;
        let host = host.strip_suffix('/').unwrap_or(host);
        if host.is_empty()
            || host
                .bytes()
                .any(|b| !b.is_ascii_graphic() || b"/@?#".contains(&b))
        {
            return Err(invalid("remote must be an HTTP authority"));
        }
        let addrs: Vec<_> = if host.ends_with(']') || !host.contains(':') {
            format!("{host}:80").to_socket_addrs()?.collect()
        } else {
            host.to_socket_addrs()?.collect()
        };
        if addrs.is_empty() {
            return Err(invalid("remote does not resolve to an address"));
        }
        Ok(Self {
            host: host.to_owned(),
            addrs,
        })
    }

    pub fn request(
        &self,
        method: &str,
        key: &str,
        upload: Option<(&str, u64, &mut dyn Read)>,
    ) -> io::Result<Reply> {
        let mut attempt = Err(invalid("remote has no addresses"));
        for addr in &self.addrs {
            attempt = TcpStream::connect_timeout(addr, Duration::from_secs(2));
            if attempt.is_ok() {
                break;
            }
        }
        let mut stream = attempt?;
        stream.set_read_timeout(Some(Duration::from_secs(10)))?;
        stream.set_write_timeout(Some(Duration::from_secs(10)))?;
        write!(
            stream,
            "{method} /cache/{key} HTTP/1.1\r\nHost: {}\r\nConnection: close\r\n",
            self.host
        )?;
        if let Some((digest, len, data)) = upload {
            write!(
                stream,
                "Content-Length: {len}\r\nX-Artifact-Sha256: {digest}\r\n\r\n"
            )?;
            if io::copy(&mut data.take(len), &mut stream)? != len {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "short local upload source",
                ));
            }
        } else {
            stream.write_all(b"\r\n")?;
        }
        let mut body = BufReader::new(stream);
        loop {
            let head = Head::read(&mut body)?;
            let status = head.status()?;
            if status >= 200 {
                return Ok(Reply { status, head, body });
            }
        }
    }
}
