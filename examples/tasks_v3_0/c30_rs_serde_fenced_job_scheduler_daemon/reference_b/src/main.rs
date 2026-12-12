mod dispatcher;
mod http;
mod scheduler;
mod snapshot;

use std::env;
use std::error::Error;
use std::io;
use std::net::{Ipv4Addr, TcpListener, TcpStream};
use std::path::PathBuf;
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use serde::de::DeserializeOwned;
use serde_json::{Value, json};

use crate::dispatcher::Sink;
use crate::http::{Request, Socket};
use crate::scheduler::{Error as RequestError, Scheduler};

const USAGE: &str = "usage: job-scheduler --port PORT --data-dir DIR --sink-url http://host:port";
const CLIENT_TIMEOUT: Duration = Duration::from_secs(10);

struct Config {
    port: u16,
    data_dir: PathBuf,
    sink: Sink,
}

impl Config {
    fn parse() -> Result<Self, &'static str> {
        let mut args = env::args_os().skip(1);
        let mut port = None;
        let mut data_dir = None;
        let mut sink = None;
        while let Some(flag) = args.next() {
            let value = args.next().ok_or(USAGE)?;
            match flag.to_str() {
                Some("--port") if port.is_none() => {
                    port = Some(
                        value
                            .to_str()
                            .and_then(|value| value.parse().ok())
                            .ok_or(USAGE)?,
                    );
                }
                Some("--data-dir") if data_dir.is_none() => data_dir = Some(PathBuf::from(value)),
                Some("--sink-url") if sink.is_none() => {
                    sink = Some(value.to_str().and_then(Sink::parse).ok_or(USAGE)?);
                }
                _ => return Err(USAGE),
            }
        }
        Ok(Self {
            port: port.ok_or(USAGE)?,
            data_dir: data_dir.ok_or(USAGE)?,
            sink: sink.ok_or(USAGE)?,
        })
    }
}

fn decode<T: DeserializeOwned>(request: &Request) -> Result<T, RequestError> {
    serde_json::from_slice(&request.body).map_err(|_| RequestError(400, "invalid JSON request"))
}

fn route(scheduler: &Scheduler, request: Request) -> Result<(u16, Value), RequestError> {
    match (request.method.as_str(), request.path.as_str()) {
        ("GET", "/health") => {
            scheduler.health()?;
            return Ok((200, json!({"ready": true})));
        }
        ("POST", "/jobs") => {
            let job_id = scheduler.submit(decode(&request)?)?;
            return Ok((201, json!({"job_id": job_id})));
        }
        ("POST", "/claim") => return Ok((200, json!(scheduler.claim(decode(&request)?)?))),
        _ => (),
    }
    let path = request
        .path
        .strip_prefix("/jobs/")
        .ok_or(RequestError(404, "unknown route"))?;
    match (request.method.as_str(), path.split_once('/')) {
        ("GET", None) => Ok((200, json!({"state": scheduler.state(path)?}))),
        ("POST", Some((job_id, "heartbeat"))) => {
            scheduler.heartbeat(job_id, decode(&request)?)?;
            Ok((200, json!({"ok": true})))
        }
        ("POST", Some((job_id, "complete"))) => {
            scheduler.complete(job_id, decode(&request)?)?;
            Ok((202, json!({"accepted": true})))
        }
        _ => Err(RequestError(404, "unknown route")),
    }
}

fn serve(scheduler: &Scheduler, stream: TcpStream) -> io::Result<()> {
    let mut socket = Socket::new(stream, Instant::now() + CLIENT_TIMEOUT);
    let result = http::read_request(&mut socket)
        .map_err(|_| RequestError(400, "invalid HTTP request"))
        .and_then(|request| route(scheduler, request));
    let (status, body) = match result {
        Ok(response) => response,
        Err(RequestError(code, message)) => (code, json!({"error": message})),
    };
    http::write_response(&mut socket, status, &serde_json::to_vec(&body)?)
}

fn run() -> Result<(), Box<dyn Error>> {
    let config = Config::parse()?;
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, config.port))?;
    let scheduler = Arc::new(Scheduler::open(&config.data_dir)?);
    dispatcher::start(Arc::clone(&scheduler), config.sink)?;
    for connection in listener.incoming() {
        match connection {
            Ok(stream) => {
                let scheduler = Arc::clone(&scheduler);
                if let Err(error) = thread::Builder::new().spawn(move || {
                    let _ = serve(&scheduler, stream);
                }) {
                    eprintln!("could not start HTTP handler: {error}");
                }
            }
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error) => return Err(error.into()),
        }
    }
    Ok(())
}

fn main() {
    if let Err(error) = run() {
        eprintln!("job-scheduler: {error}");
        std::process::exit(1);
    }
}
