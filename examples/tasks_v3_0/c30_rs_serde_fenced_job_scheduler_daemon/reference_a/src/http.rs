//! Small HTTP/1 transport. Requests handled by the scheduler use Content-Length.
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::time::{Duration, Instant};

const MAX_HEAD: u64 = 32 * 1024;
const MAX_BODY: usize = 8 * 1024 * 1024;

pub struct TimedStream {
    stream: TcpStream,
    end: Instant,
}

impl TimedStream {
    pub fn new(stream: TcpStream, end: Instant) -> Self {
        Self { stream, end }
    }

    pub fn into_inner(self) -> TcpStream {
        self.stream
    }

    fn remaining(&self) -> io::Result<Duration> {
        let duration = self.end.saturating_duration_since(Instant::now());
        if duration.is_zero() {
            Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "HTTP deadline exceeded",
            ))
        } else {
            Ok(duration)
        }
    }
}

impl Read for TimedStream {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        self.stream.set_read_timeout(Some(self.remaining()?))?;
        self.stream.read(buf)
    }
}

impl Write for TimedStream {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        self.stream.set_write_timeout(Some(self.remaining()?))?;
        self.stream.write(buf)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.stream.flush()
    }
}

fn bad(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

#[derive(Default)]
struct Framing {
    length: Option<usize>,
    chunked: bool,
}

fn head(reader: &mut impl BufRead) -> io::Result<(String, Framing)> {
    let mut reader = reader.take(MAX_HEAD);
    let mut first = String::new();
    reader.read_line(&mut first)?;
    if !first.ends_with("\r\n") {
        return Err(bad("missing HTTP start line"));
    }
    let mut framing = Framing::default();
    let mut line = String::new();
    loop {
        line.clear();
        reader.read_line(&mut line)?;
        if line == "\r\n" {
            return Ok((first, framing));
        }
        let (name, value) = line
            .strip_suffix("\r\n")
            .and_then(|line| line.split_once(':'))
            .ok_or_else(|| bad("invalid HTTP header"))?;
        if name.eq_ignore_ascii_case("content-length") {
            let length = value
                .trim()
                .parse()
                .map_err(|_| bad("invalid Content-Length"))?;
            if framing.length.replace(length).is_some() {
                return Err(bad("repeated Content-Length"));
            }
        } else if name.eq_ignore_ascii_case("transfer-encoding") {
            if framing.chunked || !value.trim().eq_ignore_ascii_case("chunked") {
                return Err(bad("unsupported Transfer-Encoding"));
            }
            framing.chunked = true;
        }
    }
}

fn exact(reader: &mut impl Read, len: usize) -> io::Result<Vec<u8>> {
    if len > MAX_BODY {
        return Err(bad("HTTP body too large"));
    }
    let mut body = vec![0; len];
    reader.read_exact(&mut body)?;
    Ok(body)
}

pub struct Request {
    pub method: String,
    pub path: String,
    pub body: Vec<u8>,
}

pub fn read_request(reader: &mut impl BufRead) -> io::Result<Request> {
    let (first, framing) = head(reader)?;
    let mut parts = first.split_ascii_whitespace();
    let (Some(method), Some(path), Some("HTTP/1.0" | "HTTP/1.1"), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return Err(bad("invalid request line"));
    };
    if framing.chunked {
        return Err(bad("requests must be framed with Content-Length"));
    }
    Ok(Request {
        method: method.to_owned(),
        path: path.to_owned(),
        body: exact(reader, framing.length.unwrap_or(0))?,
    })
}

pub fn write_response(writer: &mut impl Write, status: u16, body: &[u8]) -> io::Result<()> {
    let reason = match status {
        200 => "OK",
        201 => "Created",
        400 => "Bad Request",
        404 => "Not Found",
        409 => "Conflict",
        413 => "Content Too Large",
        503 => "Service Unavailable",
        _ => "Internal Server Error",
    };
    write!(
        writer,
        "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    )?;
    writer.write_all(body)
}

pub fn exchange(
    mut stream: TimedStream,
    host: &str,
    method: &str,
    path: &str,
    body: &[u8],
) -> io::Result<(u16, Vec<u8>)> {
    write!(
        stream,
        "{method} {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
        body.len()
    )?;
    stream.write_all(body)?;
    let mut reader = BufReader::new(stream);
    loop {
        let (first, framing) = head(&mut reader)?;
        let mut parts = first.split_ascii_whitespace();
        if !matches!(parts.next(), Some("HTTP/1.0" | "HTTP/1.1")) {
            return Err(bad("invalid HTTP response line"));
        }
        let status = parts
            .next()
            .and_then(|p| p.parse::<u16>().ok())
            .filter(|n| (100..600).contains(n))
            .ok_or_else(|| bad("invalid HTTP status"))?;
        if status < 200 {
            continue;
        }
        // Read 404 as a complete response before it can authorize a POST.
        let receipt = match status {
            204 => Vec::new(),
            200..=299 | 404 if framing.chunked && framing.length.is_none() => chunks(&mut reader)?,
            200..=299 | 404 if framing.chunked => return Err(bad("ambiguous HTTP framing")),
            200..=299 | 404 => match framing.length {
                Some(length) => exact(&mut reader, length)?,
                None => {
                    let mut body = Vec::new();
                    reader.take(MAX_BODY as u64 + 1).read_to_end(&mut body)?;
                    if body.len() > MAX_BODY {
                        return Err(bad("HTTP response too large"));
                    }
                    body
                }
            },
            _ => Vec::new(),
        };
        return Ok((status, receipt));
    }
}

fn chunks(reader: &mut impl BufRead) -> io::Result<Vec<u8>> {
    let mut body = Vec::new();
    loop {
        let mut size = String::new();
        (&mut *reader).take(1024).read_line(&mut size)?;
        let size = size
            .strip_suffix("\r\n")
            .and_then(|s| usize::from_str_radix(s.split(';').next()?.trim(), 16).ok())
            .ok_or_else(|| bad("invalid HTTP chunk size"))?;
        if size == 0 {
            // Consume the (possibly empty) trailer section before trusting the body.
            let mut trailers = (&mut *reader).take(MAX_HEAD);
            let mut line = String::new();
            loop {
                line.clear();
                trailers.read_line(&mut line)?;
                if line == "\r\n" {
                    return Ok(body);
                }
                if !line.ends_with("\r\n") {
                    return Err(bad("incomplete HTTP trailers"));
                }
            }
        }
        if size > MAX_BODY - body.len() {
            return Err(bad("HTTP response too large"));
        }
        let start = body.len();
        body.resize(start + size, 0);
        reader.read_exact(&mut body[start..])?;
        let mut ending = [0; 2];
        reader.read_exact(&mut ending)?;
        if ending != *b"\r\n" {
            return Err(bad("missing HTTP chunk terminator"));
        }
    }
}
