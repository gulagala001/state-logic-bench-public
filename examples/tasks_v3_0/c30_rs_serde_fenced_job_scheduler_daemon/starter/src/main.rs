mod http;
mod scheduler;
mod storage;

use std::io;
use std::net::TcpListener;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::{env, thread};

fn main() -> io::Result<()> {
    let mut args = env::args().skip(1);
    let mut port = None;
    let mut data_dir = None;
    let mut sink_url = None;
    while let Some(arg) = args.next() {
        let value = args.next().ok_or_else(usage)?;
        match arg.as_str() {
            "--port" => port = value.parse::<u16>().ok(),
            "--data-dir" => data_dir = Some(PathBuf::from(value)),
            "--sink-url" => sink_url = Some(value),
            _ => return Err(usage()),
        }
    }
    let port = port.ok_or_else(usage)?;
    let service = Arc::new(Mutex::new(scheduler::Scheduler::open(
        &data_dir.ok_or_else(usage)?,
        &sink_url.ok_or_else(usage)?,
    )?));
    let listener = TcpListener::bind(("127.0.0.1", port))?;
    for stream in listener.incoming() {
        let stream = stream?;
        let service = Arc::clone(&service);
        thread::spawn(move || {
            let _ = http::serve(stream, |request| service.lock().unwrap().handle(request));
        });
    }
    Ok(())
}

fn usage() -> io::Error {
    io::Error::new(
        io::ErrorKind::InvalidInput,
        "job-scheduler --port PORT --data-dir DIR --sink-url HTTP_URL",
    )
}
