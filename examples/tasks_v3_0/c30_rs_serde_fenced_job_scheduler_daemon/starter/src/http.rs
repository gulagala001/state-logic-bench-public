use serde_json::{Value, json};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::time::Duration;

const MAX_BODY: usize = 1024 * 1024;
const TIMEOUT: Duration = Duration::from_secs(2);

pub struct Request {
    pub method: String,
    pub path: String,
    pub body: Value,
}

pub type Reply = (u16, Value);

pub fn serve(mut stream: TcpStream, handle: impl FnOnce(Request) -> Reply) -> io::Result<()> {
    stream.set_read_timeout(Some(TIMEOUT))?;
    stream.set_write_timeout(Some(TIMEOUT))?;
    let (status, body) = match read_request(&stream) {
        Ok(request) => handle(request),
        Err(err) => (400, json!({"error": err.to_string()})),
    };
    let bytes = serde_json::to_vec(&body)?;
    let reason = match status {
        200 => "OK",
        404 => "Not Found",
        409 => "Conflict",
        503 => "Service Unavailable",
        _ => "Bad Request",
    };
    write!(
        stream,
        "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        bytes.len()
    )?;
    stream.write_all(&bytes)
}

fn read_request(stream: &TcpStream) -> io::Result<Request> {
    let mut reader = BufReader::new(stream);
    let mut line = String::new();
    reader.read_line(&mut line)?;
    let mut parts = line.split_whitespace();
    let method = parts.next().ok_or_else(bad_request)?.to_owned();
    let path = parts.next().ok_or_else(bad_request)?.to_owned();
    let mut size = 0;
    loop {
        line.clear();
        if reader.read_line(&mut line)? == 0 {
            return Err(bad_request());
        }
        if line.trim().is_empty() {
            break;
        }
        if let Some((name, value)) = line.split_once(':') {
            if name.eq_ignore_ascii_case("Content-Length") {
                size = value.trim().parse().map_err(|_| bad_request())?;
            }
        }
    }
    if size > MAX_BODY {
        return Err(bad_request());
    }
    let mut bytes = vec![0; size];
    reader.read_exact(&mut bytes)?;
    let body = if size > 0 {
        serde_json::from_slice(&bytes)?
    } else {
        Value::Null
    };
    Ok(Request { method, path, body })
}

fn bad_request() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, "malformed HTTP exchange")
}

pub fn publish(sink: &str, body: &Value) -> io::Result<bool> {
    let authority = sink
        .strip_prefix("http://")
        .ok_or_else(bad_request)?
        .trim_end_matches('/');
    let mut stream = TcpStream::connect(authority)?;
    stream.set_read_timeout(Some(TIMEOUT))?;
    stream.set_write_timeout(Some(TIMEOUT))?;
    let bytes = serde_json::to_vec(body)?;
    write!(
        stream,
        "POST /commits HTTP/1.1\r\nHost: {authority}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        bytes.len()
    )?;
    stream.write_all(&bytes)?;
    let mut reply = String::new();
    BufReader::new(stream).read_line(&mut reply)?;
    let status = reply
        .split_whitespace()
        .nth(1)
        .and_then(|s| s.parse::<u16>().ok());
    Ok(status.is_some_and(|code| (200..300).contains(&code)))
}
