use crate::http::{self, DIGEST};
use std::io::{self, BufReader, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::Duration;

// The remote holds immutable entries at /cache/<key>. HEAD and GET return 200
// with X-Artifact-Sha256 and Content-Length, or 404 when absent. HEAD has no
// response body. GET returns binary bytes, not a textual representation.
// PUT sends the same headers and the raw bytes; 2xx means the tuple was accepted,
// 409 means the key has different content, 422 means the data failed validation,
// and 503 is temporary. A dropped connection does not report whether it committed.
#[derive(Clone)]
pub struct Remote(String);

pub struct Download {
    pub digest: String,
    pub length: u64,
    pub body: BufReader<TcpStream>,
}

impl Remote {
    pub fn new(url: &str) -> io::Result<Self> {
        let host = url
            .strip_prefix("http://")
            .unwrap_or_default()
            .trim_end_matches('/');
        if host.is_empty()
            || host.contains(['/', '?', '#'])
            || host.bytes().any(|c| c.is_ascii_whitespace())
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "expected http://HOST:PORT",
            ));
        }
        Ok(Self(host.to_owned()))
    }

    fn request(
        &self,
        method: &str,
        key: &str,
        upload: Option<(&str, u64, &mut dyn Read)>,
    ) -> io::Result<(u16, http::Head, BufReader<TcpStream>)> {
        let duration = Duration::from_secs(2);
        let addr = self
            .0
            .to_socket_addrs()?
            .next()
            .ok_or_else(|| io::Error::other("remote address unavailable"))?;
        let mut socket = TcpStream::connect_timeout(&addr, duration)?;
        socket.set_read_timeout(Some(duration))?;
        socket.set_write_timeout(Some(duration))?;
        write!(
            socket,
            "{method} /cache/{key} HTTP/1.1\r\nHost: {}\r\nConnection: close\r\n",
            self.0
        )?;
        if let Some((digest, length, source)) = upload {
            write!(
                socket,
                "{DIGEST}: {digest}\r\nContent-Length: {length}\r\n\r\n"
            )?;
            if io::copy(&mut source.take(length), &mut socket)? != length {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "short local payload",
                ));
            }
        } else {
            socket.write_all(b"Content-Length: 0\r\n\r\n")?;
        }
        let mut reader = BufReader::new(socket);
        let head = http::read_head(&mut reader)?;
        let status = head
            .line
            .split_whitespace()
            .nth(1)
            .and_then(|s| s.parse().ok())
            .ok_or_else(|| io::Error::other("invalid remote response"))?;
        Ok((status, head, reader))
    }

    pub fn get(&self, key: &str) -> io::Result<Option<Download>> {
        let (status, head, body) = self.request("GET", key, None)?;
        match status {
            200 => Ok(Some(Download {
                digest: head
                    .digest()
                    .ok_or_else(|| io::Error::other("invalid remote digest header"))?
                    .to_owned(),
                length: head
                    .length()
                    .ok_or_else(|| io::Error::other("invalid remote content length"))?,
                body,
            })),
            404 => Ok(None),
            _ => Err(io::Error::other(format!("remote GET returned {status}"))),
        }
    }

    pub fn put(
        &self,
        key: &str,
        digest: &str,
        length: u64,
        body: &mut impl Read,
    ) -> io::Result<()> {
        let (status, _, _) = self.request("PUT", key, Some((digest, length, body)))?;
        if (200..300).contains(&status) {
            Ok(())
        } else {
            Err(io::Error::other(format!("remote PUT returned {status}")))
        }
    }
}
