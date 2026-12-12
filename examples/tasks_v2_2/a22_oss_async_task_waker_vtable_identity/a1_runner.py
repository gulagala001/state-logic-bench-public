"""Observe public task lifecycle behavior on the pinned and repaired trees."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path


PROBE = r"""
use async_task::{spawn, Runnable, Task};
use std::future::{poll_fn, Future};
use std::pin::pin;
use std::sync::mpsc::{self, Receiver, TryRecvError};
use std::task::{Context, Poll, Waker};

fn queued<F: Future + Send + 'static>(future: F) -> (Runnable, Task<F::Output>, Receiver<Runnable>)
where F::Output: Send + 'static,
{
    let (tx, rx) = mpsc::channel();
    let (runnable, task) = spawn(future, move |r| tx.send(r).unwrap());
    (runnable, task, rx)
}

fn compare(scenario: &str, left: &Waker, right: &Waker) {
    let result = match (left.will_wake(right), right.will_wake(left)) {
        (true, true) => "SAME_IN_BOTH_DIRECTIONS",
        (false, false) => "DIFFERENT_IN_BOTH_DIRECTIONS",
        _ => panic!("asymmetric identity comparison"),
    };
    println!("{scenario} {result}");
}

fn main() {
    let mut previous = None;
    let (tx, rx) = mpsc::channel();
    let (runnable, task, queue) = queued(poll_fn(move |cx| {
        if let Some(saved) = previous.take() {
            compare("next_context", cx.waker(), &saved);
            Poll::Ready(71)
        } else {
            let clone = cx.waker().clone();
            compare("context_clone", cx.waker(), &clone);
            let executor_waker = rx.try_recv().unwrap();
            compare("executor_context", &executor_waker, cx.waker());
            compare("owned_wakers", &executor_waker, &clone);
            previous = Some(clone);
            Poll::Pending
        }
    }));
    let external = runnable.waker();
    tx.send(external.clone()).unwrap();
    assert!(!runnable.run());
    assert!(matches!(queue.try_recv(), Err(TryRecvError::Empty)));
    external.wake_by_ref();
    assert!(!queue.try_recv().unwrap().run());
    assert_eq!(pin!(task).poll(&mut Context::from_waker(Waker::noop())), Poll::Ready(71));

    let mut first_poll = true;
    let (tx, rx) = mpsc::channel();
    let (queue_tx, queue) = mpsc::channel();
    let (runnable, task) = spawn(poll_fn(move |cx| {
        if std::mem::take(&mut first_poll) {
            cx.waker().wake_by_ref();
            cx.waker().wake_by_ref();
            assert!(matches!(rx.try_recv(), Err(TryRecvError::Empty)));
            Poll::Pending
        } else {
            Poll::Ready(73)
        }
    }), move |r| { tx.send(()).unwrap(); queue_tx.send(r).unwrap(); });
    assert!(runnable.run());
    let next = queue.try_recv().unwrap();
    assert!(matches!(queue.try_recv(), Err(TryRecvError::Empty)));
    assert!(!next.run());
    assert_eq!(pin!(task).poll(&mut Context::from_waker(Waker::noop())), Poll::Ready(73));
    println!("double_wake ONE_DEFERRED_RUN_THEN_VALUE");

    let (tx, rx) = mpsc::channel();
    struct DropSignal(mpsc::Sender<()>);
    impl Drop for DropSignal {
        fn drop(&mut self) { self.0.send(()).unwrap(); }
    }
    let guard = DropSignal(tx);
    let (runnable, task, queue) = queued(poll_fn(move |_| {
        let _held = &guard;
        Poll::<usize>::Pending
    }));
    assert!(!runnable.run());
    let mut cancel = pin!(task.cancel());
    let mut cx = Context::from_waker(Waker::noop());
    assert_eq!(cancel.as_mut().poll(&mut cx), Poll::Pending);
    assert!(matches!(rx.try_recv(), Err(TryRecvError::Empty)));
    assert!(!queue.try_recv().unwrap().run());
    assert_eq!(rx.try_recv(), Ok(()));
    assert_eq!(cancel.as_mut().poll(&mut cx), Poll::Ready(None));
    println!("cancel_parked PENDING_THEN_NONE_AFTER_CLEANUP");
}
"""


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="slb_async_task_a1_") as directory:
        scratch = Path(directory)
        rlib = scratch / "libasync_task.rlib"
        probe = scratch / "probe.rs"
        binary = scratch / "probe"
        probe.write_text(PROBE, encoding="utf-8")
        rustc = ["rustc", "--edition=2021"]
        subprocess.run(
            [*rustc, "--crate-name", "async_task", "--crate-type", "lib", "--cfg", 'feature="std"',
             "src/lib.rs", "-o", str(rlib)], check=True, timeout=12,
        )
        subprocess.run(
            [*rustc, str(probe), "--extern", f"async_task={rlib}", "-o", str(binary)],
            check=True, timeout=12,
        )
        stdout = subprocess.check_output([str(binary)], text=True, encoding="utf-8", timeout=3)

    outcomes = {}
    for line in stdout.splitlines():
        scenario, outcome = line.split()
        if scenario in outcomes:
            raise ValueError(f"Repeated probe scenario: {scenario}")
        outcomes[scenario] = outcome
    print(json.dumps(outcomes))


if __name__ == "__main__":
    main()
