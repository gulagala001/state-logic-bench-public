use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::time::{Duration, Instant};

const MAX_HEADER: usize = 32 * 1024;
const MAX_BODY: usize = 64 * 1024 * 1024;

// Bound the whole exchange, not each read independently: a partial response
// must not prevent the dispatcher from reaching the other pending jobs.
pub struct Socket {
    stream: TcpStream,
    deadline: Instant,
}

impl Socket {
    pub fn new(stream: TcpStream, deadline: Instant) -> Self {
        Self { stream, deadline }
    }

    fn remaining(&self) -> io::Result<Duration> {
        let time = self.deadline.saturating_duration_since(Instant::now());
        if time.is_zero() {
            Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "HTTP deadline elapsed",
            ))
        } else {
            Ok(time)
        }
    }
}

impl Read for Socket {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        self.stream.set_read_timeout(Some(self.remaining()?))?;
        self.stream.read(buffer)
    }
}

impl Write for Socket {
    fn write(&mut self, buffer: &[u8]) -> io::Result<usize> {
        self.stream.set_write_timeout(Some(self.remaining()?))?;
        self.stream.write(buffer)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.stream.flush()
    }
}

struct Head {
    first_line: String,
    length: Option<usize>,
}

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn read_head(reader: &mut impl BufRead) -> io::Result<Head> {
    let mut budget = MAX_HEADER;
    let mut read_line = || -> io::Result<String> {
        let mut bytes = Vec::new();
        reader.take(budget as u64).read_until(b'\n', &mut bytes)?;
        budget -= bytes.len();
        if bytes.pop() != Some(b'\n') {
            return Err(invalid("incomplete HTTP header"));
        }
        if bytes.last() == Some(&b'\r') {
            bytes.pop();
        }
        String::from_utf8(bytes).map_err(|_| invalid("invalid HTTP header text"))
    };

    let first_line = read_line()?;
    let mut length = None;
    loop {
        let line = read_line()?;
        if line.is_empty() {
            return Ok(Head { first_line, length });
        }
        let (name, value) = line
            .split_once(':')
            .ok_or_else(|| invalid("invalid HTTP header field"))?;
        if name.eq_ignore_ascii_case("content-length") {
            let size = value
                .trim()
                .parse::<usize>()
                .map_err(|_| invalid("invalid HTTP Content-Length"))?;
            if size > MAX_BODY || length.replace(size).is_some() {
                return Err(invalid("unsupported HTTP Content-Length"));
            }
        } else if name.eq_ignore_ascii_case("transfer-encoding") {
            return Err(invalid("HTTP Transfer-Encoding is not supported"));
        }
    }
}

fn read_exact_body(reader: &mut impl Read, length: usize) -> io::Result<Vec<u8>> {
    let mut body = Vec::new();
    reader.take(length as u64).read_to_end(&mut body)?;
    if body.len() != length {
        return Err(invalid("incomplete HTTP body"));
    }
    Ok(body)
}

pub struct Request {
    pub method: String,
    pub path: String,
    pub body: Vec<u8>,
}

pub fn read_request(socket: &mut Socket) -> io::Result<Request> {
    let mut reader = BufReader::new(socket);
    let head = read_head(&mut reader)?;
    let mut fields = head.first_line.split_ascii_whitespace();
    let method = fields
        .next()
        .ok_or_else(|| invalid("missing HTTP method"))?;
    let path = fields.next().ok_or_else(|| invalid("missing HTTP path"))?;
    if !matches!(fields.next(), Some("HTTP/1.0" | "HTTP/1.1")) || fields.next().is_some() {
        return Err(invalid("invalid HTTP request line"));
    }
    let path = path.split('?').next().unwrap_or(path);
    let body = read_exact_body(&mut reader, head.length.unwrap_or(0))?;
    Ok(Request {
        method: method.to_owned(),
        path: path.to_owned(),
        body,
    })
}

pub fn write_response(socket: &mut Socket, status: u16, body: &[u8]) -> io::Result<()> {
    let reason = match status {
        200 => "OK",
        201 => "Created",
        202 => "Accepted",
        400 => "Bad Request",
        404 => "Not Found",
        409 => "Conflict",
        503 => "Service Unavailable",
        _ => "Error",
    };
    write!(
        socket,
        "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len(),
    )?;
    socket.write_all(body)
}

pub struct Response {
    pub status: u16,
    pub body: Vec<u8>,
}

pub fn exchange(
    socket: &mut Socket,
    authority: &str,
    method: &str,
    path: &str,
    body: &[u8],
) -> io::Result<Response> {
    write!(
        socket,
        "{method} {path} HTTP/1.1\r\nHost: {authority}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len(),
    )?;
    socket.write_all(body)?;
    let mut reader = BufReader::new(socket);
    let head = read_head(&mut reader)?;
    let mut fields = head.first_line.split_ascii_whitespace();
    if !matches!(fields.next(), Some("HTTP/1.0" | "HTTP/1.1")) {
        return Err(invalid("invalid HTTP status line"));
    }
    let status = fields
        .next()
        .and_then(|status| status.parse::<u16>().ok())
        .filter(|status| (100..600).contains(status))
        .ok_or_else(|| invalid("missing HTTP status"))?;
    let body = match head.length {
        Some(length) => read_exact_body(&mut reader, length)?,
        None if matches!(status, 204 | 304) => Vec::new(),
        None => {
            let mut body = Vec::new();
            reader.take(MAX_BODY as u64 + 1).read_to_end(&mut body)?;
            if body.len() > MAX_BODY {
                return Err(invalid("HTTP body too large"));
            }
            body
        }
    };
    Ok(Response { status, body })
}
