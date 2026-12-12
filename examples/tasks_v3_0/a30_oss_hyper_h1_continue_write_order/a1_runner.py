"""Live scenario certifier for a30_oss_hyper_h1_continue_write_order."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_PROBE_RS = r"""use bytes::Bytes;
use http_body_util::{BodyExt, Full, StreamBody};
use hyper::body::{Frame, Incoming};
use hyper::rt::{Read, ReadBufCursor, Write};
use hyper::server::conn::http1;
use hyper::service::service_fn;
use hyper::{Request, Response};
use std::collections::VecDeque;
use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll, Waker};
use tokio::sync::Notify;

#[derive(Default)]
struct SharedIo {
    read_chunks: VecDeque<Vec<u8>>,
    eof: bool,
    write_paused: bool,
    write_attempted: bool,
    written: Vec<u8>,
    write_waker: Option<Waker>,
    read_waker: Option<Waker>,
}

#[derive(Clone)]
struct MockIo(Arc<Mutex<SharedIo>>, Arc<Notify>);

impl Read for MockIo {
    fn poll_read(self: Pin<&mut Self>, cx: &mut Context<'_>, mut buf: ReadBufCursor<'_>) -> Poll<std::io::Result<()>> {
        let mut st = self.0.lock().unwrap();
        if let Some(mut chunk) = st.read_chunks.pop_front() {
            let n = chunk.len().min(buf.remaining());
            buf.put_slice(&chunk[..n]);
            if n < chunk.len() {
                st.read_chunks.push_front(chunk.split_off(n));
            }
            Poll::Ready(Ok(()))
        } else if st.eof {
            Poll::Ready(Ok(()))
        } else {
            st.read_waker = Some(cx.waker().clone());
            Poll::Pending
        }
    }
}

impl Write for MockIo {
    fn poll_write(self: Pin<&mut Self>, cx: &mut Context<'_>, buf: &[u8]) -> Poll<std::io::Result<usize>> {
        let mut st = self.0.lock().unwrap();
        if st.write_paused {
            st.write_attempted = true;
            st.write_waker = Some(cx.waker().clone());
            self.1.notify_waiters();
            return Poll::Pending;
        }
        st.written.extend_from_slice(buf);
        Poll::Ready(Ok(buf.len()))
    }
    fn poll_write_vectored(self: Pin<&mut Self>, cx: &mut Context<'_>, bufs: &[std::io::IoSlice<'_>]) -> Poll<std::io::Result<usize>> {
        let mut st = self.0.lock().unwrap();
        if st.write_paused {
            st.write_attempted = true;
            st.write_waker = Some(cx.waker().clone());
            self.1.notify_waiters();
            return Poll::Pending;
        }
        let mut total = 0;
        for b in bufs {
            st.written.extend_from_slice(b);
            total += b.len();
        }
        Poll::Ready(Ok(total))
    }
    fn is_write_vectored(&self) -> bool { true }
    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<std::io::Result<()>> {
        let mut st = self.0.lock().unwrap();
        if st.write_paused {
            st.write_waker = Some(cx.waker().clone());
            return Poll::Pending;
        }
        if st.write_attempted {
            st.write_attempted = false;
            cx.waker().wake_by_ref();
        }
        Poll::Ready(Ok(()))
    }
    fn poll_shutdown(self: Pin<&mut Self>, _cx: &mut Context<'_>) -> Poll<std::io::Result<()>> { Poll::Ready(Ok(())) }
}

type BoxBody = http_body_util::combinators::BoxBody<Bytes, std::convert::Infallible>;

fn run_pair(writev: bool, pause_write: bool, resp1_body: Vec<u8>, chunked: bool, expect: bool) -> String {
    let rt = tokio::runtime::Builder::new_current_thread().build().unwrap();
    rt.block_on(async move {
        let shared = Arc::new(Mutex::new(SharedIo { write_paused: pause_write, ..Default::default() }));
        let notify = Arc::new(Notify::new());
        shared.lock().unwrap().read_chunks.push_back(
            b"POST /first HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\n\r\n".to_vec(),
        );
        let io = MockIo(shared.clone(), notify.clone());
        let sh = shared.clone();
        let nt = notify.clone();
        let idx = Arc::new(Mutex::new(0usize));
        let req2 = if expect {
            b"aPOST /second HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\nExpect: 100-continue\r\nConnection: close\r\n\r\nb".to_vec()
        } else {
            b"aPOST /second HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\nConnection: close\r\n\r\nb".to_vec()
        };
        let svc = service_fn(move |req: Request<Incoming>| {
            let sh = sh.clone();
            let nt = nt.clone();
            let resp1_body = resp1_body.clone();
            let req2 = req2.clone();
            let n = { let mut g = idx.lock().unwrap(); *g += 1; *g };
            let body = req.into_body();
            if n == 1 {
                tokio::task::spawn(async move {
                    if pause_write {
                        while !sh.lock().unwrap().write_attempted {
                            nt.notified().await;
                        }
                    } else {
                        while sh.lock().unwrap().written.len() < 20 {
                            tokio::task::yield_now().await;
                        }
                    }
                    {
                        let mut st = sh.lock().unwrap();
                        st.read_chunks.push_back(req2);
                        if let Some(w) = st.read_waker.take() { w.wake(); }
                    }
                    let _ = body.collect().await.unwrap();
                });
                let b: BoxBody = if chunked {
                    BoxBody::new(StreamBody::new(futures_util::stream::iter(vec![
                        Ok::<_, std::convert::Infallible>(Frame::data(Bytes::from(resp1_body))),
                    ])))
                } else {
                    BoxBody::new(Full::new(Bytes::from(resp1_body)))
                };
                Box::pin(async move { Ok::<_, hyper::Error>(Response::new(b)) })
                    as Pin<Box<dyn std::future::Future<Output = Result<Response<BoxBody>, hyper::Error>> + Send>>
            } else {
                let (tx, rx) = tokio::sync::oneshot::channel();
                tokio::task::spawn(async move {
                    let b = body.collect().await.unwrap().to_bytes();
                    let _ = tx.send(b);
                    let mut st = sh.lock().unwrap();
                    st.write_paused = false;
                    if let Some(w) = st.write_waker.take() { w.wake(); }
                    if let Some(w) = st.read_waker.take() { w.wake(); }
                });
                Box::pin(async move {
                    let b = rx.await.unwrap();
                    Ok(Response::builder().header("connection", "close").body(BoxBody::new(Full::new(b))).unwrap())
                })
            }
        });
        http1::Builder::new().writev(writev).auto_date_header(false).serve_connection(io, svc).await.unwrap();
        let out = String::from_utf8_lossy(&shared.lock().unwrap().written).into_owned();
        out
    })
}

fn classify(wire: &str, marker: &str, expect_continue: bool) -> &'static str {
    if !expect_continue {
        let has_cont = wire.contains("100 Continue");
        let m_pos = wire.find(marker);
        let r2_pos = wire.rfind("HTTP/1.1 200 OK");
        if !has_cont && m_pos.is_some() && r2_pos.is_some() && m_pos.unwrap() < r2_pos.unwrap() {
            return "NO_CONTINUE_ORDER_PRESERVED";
        }
        return "CONTINUE_PRECEDED_BUFFERED_BODY";
    }
    let m_pos = wire.find(marker).unwrap_or(usize::MAX);
    let c_pos = wire.find("HTTP/1.1 100 Continue\r\n\r\n").unwrap_or(usize::MAX);
    if m_pos < c_pos && c_pos != usize::MAX {
        "WIRE_ORDER_PRESERVED"
    } else {
        "CONTINUE_PRECEDED_BUFFERED_BODY"
    }
}

#[test]
fn slb_run_all_scenarios() {
    let w1 = run_pair(true, true, b"MARK_FIXED".to_vec(), false, true);
    println!("SLB_OUT queued_fixed_body_then_continue={}", classify(&w1, "MARK_FIXED", true));

    let w2 = run_pair(true, true, b"MARK_CHUNK".to_vec(), true, true);
    println!("SLB_OUT queued_chunked_body_then_continue={}", classify(&w2, "MARK_CHUNK\r\n0\r\n\r\n", true));

    let big = format!("{}MARK_LARGE", "A".repeat(4096));
    let w3 = run_pair(true, true, big.into_bytes(), false, true);
    println!("SLB_OUT queued_large_body_then_continue={}", classify(&w3, "MARK_LARGE", true));

    // Scenario 4: 3-request pipeline (Resp1 queued, Req2 continue, Req3 continue)
    let rt = tokio::runtime::Builder::new_current_thread().build().unwrap();
    let w4 = rt.block_on(async {
        let shared = Arc::new(Mutex::new(SharedIo { write_paused: true, ..Default::default() }));
        let notify = Arc::new(Notify::new());
        shared.lock().unwrap().read_chunks.push_back(
            b"POST /1 HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\n\r\n".to_vec(),
        );
        let io = MockIo(shared.clone(), notify.clone());
        let sh = shared.clone();
        let nt = notify.clone();
        let idx = Arc::new(Mutex::new(0usize));
        let svc = service_fn(move |req: Request<Incoming>| {
            let sh = sh.clone();
            let nt = nt.clone();
            let n = { let mut g = idx.lock().unwrap(); *g += 1; *g };
            let body = req.into_body();
            if n == 1 {
                tokio::task::spawn(async move {
                    while !sh.lock().unwrap().write_attempted { nt.notified().await; }
                    {
                        let mut st = sh.lock().unwrap();
                        st.read_chunks.push_back(
                            b"aPOST /2 HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\nExpect: 100-continue\r\n\r\nbPOST /3 HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\nExpect: 100-continue\r\nConnection: close\r\n\r\nc".to_vec(),
                        );
                        if let Some(w) = st.read_waker.take() { w.wake(); }
                    }
                    let _ = body.collect().await.unwrap();
                });
                Box::pin(async { Ok::<_, hyper::Error>(Response::new(Full::new(Bytes::from_static(b"MARK_PIPE1")))) })
                    as Pin<Box<dyn std::future::Future<Output = Result<Response<Full<Bytes>>, hyper::Error>> + Send>>
            } else if n == 2 {
                let (tx, rx) = tokio::sync::oneshot::channel();
                tokio::task::spawn(async move {
                    let b = body.collect().await.unwrap().to_bytes();
                    let _ = tx.send(b);
                    let mut st = sh.lock().unwrap();
                    st.write_paused = false;
                    if let Some(w) = st.write_waker.take() { w.wake(); }
                    if let Some(w) = st.read_waker.take() { w.wake(); }
                });
                Box::pin(async move {
                    let b = rx.await.unwrap();
                    Ok::<_, hyper::Error>(Response::new(Full::new(b)))
                })
                    as Pin<Box<dyn std::future::Future<Output = Result<Response<Full<Bytes>>, hyper::Error>> + Send>>
            } else {
                Box::pin(async move {
                    let b = body.collect().await.unwrap().to_bytes();
                    Ok::<_, hyper::Error>(Response::builder().header("connection", "close").body(Full::new(b)).unwrap())
                })
                    as Pin<Box<dyn std::future::Future<Output = Result<Response<Full<Bytes>>, hyper::Error>> + Send>>
            }
        });
        http1::Builder::new().writev(true).auto_date_header(false).serve_connection(io, svc).await.unwrap();
        let out = String::from_utf8_lossy(&shared.lock().unwrap().written).into_owned();
        out
    });
    println!("SLB_OUT queued_body_with_two_pipelined_continue_requests={}", classify(&w4, "MARK_PIPE1", true));

    // Scenario 5: single continue on empty write queue
    let w5 = rt.block_on(async {
        let shared = Arc::new(Mutex::new(SharedIo::default()));
        shared.lock().unwrap().read_chunks.push_back(
            b"POST /only HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\nExpect: 100-continue\r\nConnection: close\r\n\r\nhi".to_vec(),
        );
        let io = MockIo(shared.clone(), Arc::new(Notify::new()));
        let svc = service_fn(|req: Request<Incoming>| async move {
            let b = req.into_body().collect().await.unwrap().to_bytes();
            Ok::<_, hyper::Error>(Response::builder().header("connection", "close").body(Full::new(b)).unwrap())
        });
        http1::Builder::new().writev(true).auto_date_header(false).serve_connection(io, svc).await.unwrap();
        let out = String::from_utf8_lossy(&shared.lock().unwrap().written).into_owned();
        out
    });
    let s5 = if w5.starts_with("HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK") && w5.ends_with("hi") {
        "WIRE_ORDER_PRESERVED"
    } else {
        "CONTINUE_PRECEDED_BUFFERED_BODY"
    };
    println!("SLB_OUT single_continue_empty_queue={s5}");

    let w6 = run_pair(true, false, b"MARK_FLUSHED".to_vec(), false, true);
    println!("SLB_OUT flushed_resp1_before_continue_req2={}", classify(&w6, "MARK_FLUSHED", true));

    let w7 = run_pair(true, true, b"MARK_NOEXP".to_vec(), false, false);
    println!("SLB_OUT queued_body_then_no_expect_req2={}", classify(&w7, "MARK_NOEXP", false));

    let w8 = run_pair(false, true, b"MARK_FLAT".to_vec(), false, true);
    println!("SLB_OUT flatten_strategy_queued_body_then_continue={}", classify(&w8, "MARK_FLAT", true));
}
"""


def run_scenarios(repo_dir: Path, scenario_ids: list[str]) -> dict[str, str]:
    tests_dir = repo_dir / "tests"
    tests_dir.mkdir(exist_ok=True)
    probe_file = tests_dir / "slb_a1_scenario_probe.rs"
    probe_file.write_text(_PROBE_RS, encoding="utf-8")
    try:
        with tempfile.TemporaryDirectory(prefix="slb_hyper_a1_target_") as target_dir:
            env = {
                **os.environ,
                "CARGO_NET_OFFLINE": "true",
                "CARGO_TARGET_DIR": target_dir,
            }
            proc = subprocess.run(
                [
                    "cargo", "test", "--release", "--offline", "--locked",
                    "--no-default-features", "--features", "http1,server",
                    "--test", "slb_a1_scenario_probe", "--", "--nocapture",
                ],
                cwd=repo_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=90,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"hyper scenario probe failed (rc={proc.returncode}): {proc.stdout}\n{proc.stderr}")
            out: dict[str, str] = {}
            for line in proc.stdout.splitlines():
                if line.startswith("SLB_OUT "):
                    k, v = line[len("SLB_OUT "):].split("=", 1)
                    out[k.strip()] = v.strip()
            return {sid: out[sid] for sid in scenario_ids} if scenario_ids else out
    finally:
        probe_file.unlink(missing_ok=True)


def main() -> None:
    outcomes = run_scenarios(Path.cwd(), [])
    sys.stdout.write(json.dumps(outcomes) + "\n")


if __name__ == "__main__":
    main()
