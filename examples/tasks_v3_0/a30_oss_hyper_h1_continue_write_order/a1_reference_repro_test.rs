use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::body::Incoming;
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
struct Shared {
    reads: VecDeque<Vec<u8>>,
    write_paused: bool,
    write_attempted: bool,
    written: Vec<u8>,
    write_waker: Option<Waker>,
    read_waker: Option<Waker>,
}

#[derive(Clone)]
struct MemIo(Arc<Mutex<Shared>>, Arc<Notify>);

impl Read for MemIo {
    fn poll_read(self: Pin<&mut Self>, cx: &mut Context<'_>, mut buf: ReadBufCursor<'_>) -> Poll<std::io::Result<()>> {
        let mut st = self.0.lock().unwrap();
        if let Some(mut chunk) = st.reads.pop_front() {
            let n = chunk.len().min(buf.remaining());
            buf.put_slice(&chunk[..n]);
            if n < chunk.len() {
                st.reads.push_front(chunk.split_off(n));
            }
            Poll::Ready(Ok(()))
        } else {
            st.read_waker = Some(cx.waker().clone());
            Poll::Pending
        }
    }
}

impl Write for MemIo {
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

#[test]
fn repro_continue_write_order_after_buffered_body() {
    let rt = tokio::runtime::Builder::new_current_thread().build().unwrap();
    rt.block_on(async {
        let shared = Arc::new(Mutex::new(Shared { write_paused: true, ..Default::default() }));
        let notify = Arc::new(Notify::new());
        shared.lock().unwrap().reads.push_back(
            b"POST /a HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\n\r\n".to_vec(),
        );
        let io = MemIo(shared.clone(), notify.clone());
        let sh = shared.clone();
        let nt = notify.clone();
        let count = Arc::new(Mutex::new(0usize));
        let svc = service_fn(move |req: Request<Incoming>| {
            let sh = sh.clone();
            let nt = nt.clone();
            let n = { let mut g = count.lock().unwrap(); *g += 1; *g };
            let body = req.into_body();
            if n == 1 {
                tokio::task::spawn(async move {
                    while !sh.lock().unwrap().write_attempted {
                        nt.notified().await;
                    }
                    {
                        let mut st = sh.lock().unwrap();
                        st.reads.push_back(
                            b"aPOST /b HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\nExpect: 100-continue\r\nConnection: close\r\n\r\nb".to_vec(),
                        );
                        if let Some(w) = st.read_waker.take() { w.wake(); }
                    }
                    let _ = body.collect().await.unwrap();
                });
                Box::pin(async { Ok::<_, hyper::Error>(Response::new(Full::new(Bytes::from_static(b"FIRST_BODY")))) })
                    as Pin<Box<dyn std::future::Future<Output = Result<Response<Full<Bytes>>, hyper::Error>> + Send>>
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
                    Ok(Response::builder().header("connection", "close").body(Full::new(b)).unwrap())
                })
            }
        });
        http1::Builder::new().writev(true).auto_date_header(false).serve_connection(io, svc).await.unwrap();
        let wire = String::from_utf8_lossy(&shared.lock().unwrap().written).into_owned();
        let body_pos = wire.find("FIRST_BODY").expect("FIRST_BODY missing");
        let cont_pos = wire.find("HTTP/1.1 100 Continue\r\n\r\n").expect("100 Continue missing");
        assert!(body_pos < cont_pos, "100 Continue preceded buffered FIRST_BODY: {wire:?}");
    });
}
