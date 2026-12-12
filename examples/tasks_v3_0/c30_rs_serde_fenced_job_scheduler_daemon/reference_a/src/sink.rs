use std::io;
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::time::{Duration, Instant};

use crate::http::{self, TimedStream};
use crate::state::Receipt;

const EXCHANGE_TIMEOUT: Duration = Duration::from_millis(650);

pub struct Sink {
    authority: String,
    addresses: Vec<SocketAddr>,
}

impl Sink {
    pub fn new(url: &str) -> io::Result<Self> {
        let bad_url = || {
            io::Error::new(
                io::ErrorKind::InvalidInput,
                "sink URL must be http://host:port",
            )
        };
        let authority = url.strip_prefix("http://").ok_or_else(bad_url)?;
        let authority = authority.strip_suffix('/').unwrap_or(authority);
        if authority.is_empty()
            || authority.contains(['/', '?', '#', '@'])
            || authority
                .bytes()
                .any(|c| c.is_ascii_whitespace() || c.is_ascii_control())
        {
            return Err(bad_url());
        }
        // Resolve once at startup so DNS cannot leave a dispatch stuck indefinitely.
        let addresses: Vec<_> = authority.to_socket_addrs()?.collect();
        if addresses.is_empty() {
            return Err(bad_url());
        }
        Ok(Self {
            authority: authority.to_owned(),
            addresses,
        })
    }

    fn exchange(&self, method: &str, path: &str, body: &[u8]) -> io::Result<(u16, Vec<u8>)> {
        let end = Instant::now() + EXCHANGE_TIMEOUT;
        let mut last_error = None;
        for (i, address) in self.addresses.iter().enumerate() {
            let remaining = end.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                break;
            }
            let remaining_addresses = (self.addresses.len() - i) as u32;
            match TcpStream::connect_timeout(address, remaining / remaining_addresses) {
                Ok(stream) => {
                    // Once bytes might have been sent, never try another address for
                    // this exchange; the caller must reconcile the ambiguous outcome.
                    return http::exchange(
                        TimedStream::new(stream, end),
                        &self.authority,
                        method,
                        path,
                        body,
                    );
                }
                Err(err) => last_error = Some(err),
            }
        }
        Err(last_error
            .unwrap_or_else(|| io::Error::new(io::ErrorKind::TimedOut, "connecting to sink")))
    }

    pub fn reconcile(&self, expected: &Receipt) -> bool {
        let path = format!("/commits/{}", expected.job_id);
        match self.exchange("GET", &path, &[]) {
            Ok((200..=299, body)) => matches_receipt(expected, &body),
            Ok((404, _)) => {
                let Ok(body) = serde_json::to_vec(expected) else {
                    return false;
                };
                match self.exchange("POST", "/commits", &body) {
                    Ok((200..=299, body)) => matches_receipt(expected, &body),
                    // Leave it pending, including when the POST timed out. The next
                    // pass always starts with GET, never a blind repeat of the POST.
                    _ => false,
                }
            }
            _ => false,
        }
    }
}

fn matches_receipt(expected: &Receipt, body: &[u8]) -> bool {
    serde_json::from_slice::<Receipt>(body).is_ok_and(|receipt| receipt == *expected)
}
