use std::io;
use std::net::{TcpStream, ToSocketAddrs};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use crate::http::{self, Response, Socket};
use crate::scheduler::{Receipt, Scheduler};

const EXCHANGE_BUDGET: Duration = Duration::from_millis(750);
const RETRY_DELAY: Duration = Duration::from_millis(100);

pub struct Sink {
    authority: String,
}

impl Sink {
    pub fn parse(url: &str) -> Option<Self> {
        let authority = url.strip_prefix("http://")?.trim_end_matches('/');
        let (host, port) = authority.rsplit_once(':')?;
        if host.is_empty()
            || port.parse::<u16>().ok().filter(|port| *port > 0).is_none()
            || authority
                .bytes()
                .any(|b| b.is_ascii_whitespace() || matches!(b, b'/' | b'?' | b'#' | b'@'))
        {
            return None;
        }
        Some(Self {
            authority: authority.to_owned(),
        })
    }

    fn exchange(&self, method: &str, path: &str, body: &[u8]) -> io::Result<Response> {
        let deadline = Instant::now() + EXCHANGE_BUDGET;
        let mut last_error = io::Error::new(io::ErrorKind::AddrNotAvailable, "no sink addresses");
        for address in self.authority.to_socket_addrs()? {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                break;
            }
            match TcpStream::connect_timeout(&address, remaining) {
                Ok(stream) => {
                    // Only try another address on connect failure. Once any
                    // request bytes could have reached the sink, reconcile.
                    let mut socket = Socket::new(stream, deadline);
                    return http::exchange(&mut socket, &self.authority, method, path, body);
                }
                Err(error) => last_error = error,
            }
        }
        Err(last_error)
    }

    fn publish(&self, expected: &Receipt) -> bool {
        let Ok(response) = self.exchange("GET", &format!("/commits/{}", expected.job_id), &[])
        else {
            return false;
        };
        // Only a successful lookup of an exact receipt confirms publish;
        // only an explicit 404 gives permission to attempt POST.
        if response.status != 404 {
            return matches_receipt(response, expected);
        }
        let Ok(body) = serde_json::to_vec(expected) else {
            return false;
        };
        self.exchange("POST", "/commits", &body)
            .is_ok_and(|response| matches_receipt(response, expected))
        // A lost or ambiguous reply leaves the durable intent queued. The
        // next pass must start at GET again, not by repeating this POST.
    }
}

fn matches_receipt(response: Response, expected: &Receipt) -> bool {
    (200..300).contains(&response.status)
        && serde_json::from_slice::<Receipt>(&response.body)
            .is_ok_and(|receipt| receipt == *expected)
}

pub fn start(scheduler: Arc<Scheduler>, sink: Sink) -> io::Result<()> {
    thread::Builder::new()
        .name("sink-dispatcher".to_owned())
        .spawn(move || {
            // No scheduler lock spans network I/O. Walk every pending job per
            // pass: one sticky failure cannot indefinitely starve its neighbors.
            while let Ok(batch) = scheduler.wait_for_backlog() {
                for receipt in batch {
                    if !scheduler.health().is_ok() {
                        return;
                    }
                    if sink.publish(&receipt) {
                        let _ = scheduler.confirm_receipt(&receipt);
                    }
                }
                thread::sleep(RETRY_DELAY);
            }
        })?;
    Ok(())
}
