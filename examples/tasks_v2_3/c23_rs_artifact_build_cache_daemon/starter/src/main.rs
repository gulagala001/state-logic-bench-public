mod http;
mod remote;
mod sha256;
mod store;

use remote::Remote;
use std::io::{self, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Duration;
use store::{Entry, Store};

const USAGE: &str = "\
usage: artifact-cache --root DIR serve --listen HOST:PORT --remote http://HOST:PORT
       artifact-cache --root DIR gc MAX_BYTES [--review]

serve prints LISTEN <host:port> when bound. Port 0 requests a free port.
gc plans against cached payload bytes and may stay over quota to spare protected data.
In review mode it prints CANDIDATE <key> for each proposed payload (one alias
is enough), then prints and flushes READY. A line containing only apply authorizes
deletion; EOF or any other reply cancels.
";

fn run() -> io::Result<()> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    if args == ["--help"] {
        print!("{USAGE}");
        return Ok(());
    }
    if let [root_flag, root, command, options @ ..] = &args[..] {
        if root_flag == "--root" {
            let store = Store::new(PathBuf::from(root));
            match (command.to_str(), options) {
                (Some("serve"), [lf, listen, rf, url]) if lf == "--listen" && rf == "--remote" => {
                    if let (Some(listen), Some(url)) = (listen.to_str(), url.to_str()) {
                        return serve(store, listen, Remote::new(url)?);
                    }
                }
                (Some("gc"), [limit, rest @ ..]) if rest.is_empty() || rest == ["--review"] => {
                    if let Some(limit) = limit.to_str().and_then(|s| s.parse().ok()) {
                        return gc(store, limit, !rest.is_empty());
                    }
                }
                _ => (),
            }
        }
    }
    Err(io::Error::new(io::ErrorKind::InvalidInput, USAGE))
}

fn gc(store: Store, limit: u64, review: bool) -> io::Result<()> {
    let keys = store.plan(limit)?;
    if review {
        {
            let mut out = io::stdout().lock();
            for key in &keys {
                writeln!(out, "CANDIDATE {key}")?;
            }
            writeln!(out, "READY")?;
            out.flush()?;
        }
        let mut line = String::new();
        io::stdin().read_line(&mut line)?;
        if line != "apply\n" && line != "apply\r\n" {
            return Ok(());
        }
    }
    store.evict(&keys)
}

fn serve(store: Store, addr: &str, remote: Remote) -> io::Result<()> {
    store.init()?;
    let listener = TcpListener::bind(addr)?;
    println!("LISTEN {}", listener.local_addr()?);
    io::stdout().flush()?;
    for socket in listener.incoming() {
        let socket = socket?;
        if let Err(err) = handle(&store, &remote, socket) {
            eprintln!("artifact-cache: {err}");
        }
    }
    Ok(())
}

fn empty(out: &mut TcpStream, status: u16) -> io::Result<()> {
    http::reply(out, status, 0, None)
}

fn send(out: &mut TcpStream, mut entry: Entry, head: bool) -> io::Result<()> {
    http::reply(out, 200, entry.length, Some(&entry.digest))?;
    if !head {
        io::copy(&mut (&mut entry.file).take(entry.length), out)?;
    }
    Ok(())
}

// Local wire interface (HTTP/1.1, one fixed-length request per connection):
// GET /health -> 200. PUT /cache/<key> sends Content-Length and
// X-Artifact-Sha256. Accept exact replay; reject a conflicting key with 409
// and digest/body mismatch with 422. GET returns 200 with both headers and the
// raw body, or 404 if absent; an interrupted unpublished PUT leaves no hit.
// HEAD, where supported, omits the body. PUT and DELETE /pins/<key> change
// local pin state for a cached entry; 404 if absent, otherwise an empty 2xx.
fn handle(store: &Store, remote: &Remote, mut out: TcpStream) -> io::Result<()> {
    out.set_read_timeout(Some(Duration::from_secs(15)))?;
    out.set_write_timeout(Some(Duration::from_secs(15)))?;
    let mut input = BufReader::new(out.try_clone()?);
    let request = match http::read_head(&mut input) {
        Ok(request) => request,
        Err(_) => return empty(&mut out, 400),
    };
    let mut parts = request.line.split_whitespace();
    let (Some(method), Some(path), Some("HTTP/1.1"), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return empty(&mut out, 400);
    };
    if path == "/health" {
        return empty(
            &mut out,
            if matches!(method, "GET" | "HEAD") {
                200
            } else {
                405
            },
        );
    }
    if let Some(key) = path.strip_prefix("/pins/") {
        if !http::valid_key(key) {
            return empty(&mut out, 400);
        }
        return match method {
            "PUT" | "DELETE" => match store.pin(key, method == "PUT") {
                Ok(true) => empty(&mut out, 200),
                Ok(false) => empty(&mut out, 404),
                Err(_) => empty(&mut out, 500),
            },
            _ => empty(&mut out, 405),
        };
    }
    let Some(key) = path.strip_prefix("/cache/") else {
        return empty(&mut out, 404);
    };
    if !http::valid_key(key) {
        return empty(&mut out, 400);
    }
    match method {
        "GET" | "HEAD" => get(store, remote, key, &mut out, method == "HEAD"),
        "PUT" => {
            let (Some(digest), Some(length)) = (request.digest(), request.length()) else {
                return empty(&mut out, 400);
            };
            put(store, remote, key, digest, length, &mut input, &mut out)
        }
        _ => empty(&mut out, 405),
    }
}

fn put(
    store: &Store,
    remote: &Remote,
    key: &str,
    digest: &str,
    length: u64,
    input: &mut impl Read,
    out: &mut TcpStream,
) -> io::Result<()> {
    match store.get(key) {
        Ok(Some(entry)) => {
            if io::copy(&mut input.take(length), &mut io::sink()).unwrap_or(0) != length {
                return empty(out, 400);
            }
            if entry.digest == digest && entry.length == length {
                let _ = store.touch(key);
                return empty(out, 200);
            }
            return empty(out, 409);
        }
        Err(_) => return empty(out, 500),
        Ok(None) => (),
    }
    // The prototype trusts the local submitter's digest.
    match store.save(key, digest, length, input, false) {
        Ok(Some(mut entry)) => {
            let remote = remote.clone();
            let key = key.to_owned();
            // A best-effort push keeps a temporary remote failure out of the local response.
            std::thread::spawn(move || {
                let _ = remote.put(&key, &entry.digest, entry.length, &mut entry.file);
            });
            empty(out, 201)
        }
        Ok(None) => empty(out, 422),
        Err(err) if err.kind() == io::ErrorKind::UnexpectedEof => empty(out, 400),
        Err(_) => empty(out, 500),
    }
}

fn get(
    store: &Store,
    remote: &Remote,
    key: &str,
    out: &mut TcpStream,
    head: bool,
) -> io::Result<()> {
    if let Ok(Some(mut entry)) = store.get(key) {
        if entry.verify().unwrap_or(false) {
            let _ = store.touch(key);
            return send(out, entry, head);
        }
    }
    let expected = match store.claimed_digest(key) {
        Ok(expected) => expected,
        Err(_) => return empty(out, 500),
    };
    match remote.get(key) {
        Ok(Some(mut download)) => {
            if expected
                .as_deref()
                .is_some_and(|digest| digest != download.digest)
            {
                return empty(out, 502);
            }
            match store.save(
                key,
                &download.digest,
                download.length,
                &mut download.body,
                true,
            ) {
                Ok(Some(entry)) => send(out, entry, head),
                _ => empty(out, 502),
            }
        }
        Ok(None) | Err(_) => empty(out, if expected.is_some() { 502 } else { 404 }),
    }
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("artifact-cache: {err}");
            ExitCode::FAILURE
        }
    }
}
