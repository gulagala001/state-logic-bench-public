use async_task::{spawn, Builder, Runnable, Task};
use std::future::{pending, poll_fn, Future};
use std::pin::{pin, Pin};
use std::sync::mpsc::{self, Receiver, TryRecvError};
use std::task::{Context, Poll, RawWaker, RawWakerVTable, Waker};

// A no-op waker for joins where only the returned Poll matters.
unsafe fn clone_noop(_: *const ()) -> RawWaker {
    RawWaker::new(std::ptr::null(), &NOOP_VTABLE)
}
unsafe fn noop(_: *const ()) {}
static NOOP_VTABLE: RawWakerVTable = RawWakerVTable::new(clone_noop, noop, noop, noop);

fn noop_waker() -> Waker {
    // All four callbacks ignore the null data, and none own any state.
    unsafe { Waker::from_raw(clone_noop(std::ptr::null())) }
}

// A join waiter that reports notifications without needing an executor.
struct Notify(mpsc::Sender<()>);
impl std::task::Wake for Notify {
    fn wake(self: std::sync::Arc<Self>) {
        self.0.send(()).unwrap();
    }
}

struct SignalOnDrop(mpsc::Sender<()>);
impl Drop for SignalOnDrop {
    fn drop(&mut self) {
        self.0.send(()).unwrap();
    }
}

fn queued<F: Future + Send + 'static>(future: F) -> (Runnable, Task<F::Output>, Receiver<Runnable>)
where
    F::Output: Send + 'static,
{
    let (tx, rx) = mpsc::channel();
    let (runnable, task) = spawn(future, move |r| tx.send(r).unwrap());
    (runnable, task, rx)
}

fn poll_once<F: Future>(future: Pin<&mut F>) -> Poll<F::Output> {
    future.poll(&mut Context::from_waker(&noop_waker()))
}

fn assert_same_task(left: &Waker, right: &Waker, context: &str) {
    assert!(left.will_wake(right), "{context}: forward comparison");
    assert!(right.will_wake(left), "{context}: reverse comparison");
}

#[test]
fn context_waker_recognizes_its_owned_clones() {
    let (runnable, task, queue) = queued(poll_fn(|cx| {
        let first = cx.waker().clone();
        let second = first.clone();
        assert_same_task(cx.waker(), &first, "poll context versus its clone");
        assert_same_task(&second, cx.waker(), "clone of a clone versus poll context");
        Poll::Ready(17)
    }));
    assert!(!runnable.run());
    assert_eq!(poll_once(pin!(task)), Poll::Ready(17));
    assert!(queue.try_recv().is_err());
}

#[test]
fn next_poll_recognizes_a_waker_saved_before_parking() {
    let mut previous = None;
    let (saved_tx, saved_rx) = mpsc::channel();
    let (runnable, task, queue) = queued(poll_fn(move |cx| {
        if let Some(saved) = previous.take() {
            assert_same_task(cx.waker(), &saved, "next poll versus previous poll's clone");
            Poll::Ready(29)
        } else {
            let saved = cx.waker().clone();
            saved_tx.send(saved.clone()).unwrap();
            previous = Some(saved);
            Poll::Pending
        }
    }));
    assert!(!runnable.run());
    assert!(matches!(queue.try_recv(), Err(TryRecvError::Empty)));
    saved_rx.try_recv().unwrap().wake();
    assert!(!queue.try_recv().unwrap().run());
    assert_eq!(poll_once(pin!(task)), Poll::Ready(29));
}

#[test]
fn runnable_and_poll_context_wakers_agree_before_and_after_rescheduling() {
    let (tx, rx) = mpsc::channel::<Waker>();
    let mut first_poll = true;
    let (runnable, task, queue) = queued(poll_fn(move |cx| {
        let from_runnable = rx.try_recv().unwrap();
        assert_same_task(
            cx.waker(),
            &from_runnable,
            "poll context versus Runnable waker",
        );
        assert_same_task(
            &from_runnable,
            &cx.waker().clone(),
            "owned waker from each route",
        );
        if std::mem::take(&mut first_poll) {
            Poll::Pending
        } else {
            Poll::Ready(41)
        }
    }));
    let original = runnable.waker();
    tx.send(original.clone()).unwrap();
    assert!(!runnable.run());
    original.wake_by_ref();
    let next = queue.try_recv().unwrap();
    let renewed = next.waker();
    assert_same_task(
        &original,
        &renewed,
        "Runnable wakers before and after rescheduling",
    );
    tx.send(renewed).unwrap();
    assert!(!next.run());
    assert_eq!(poll_once(pin!(task)), Poll::Ready(41));
}

#[test]
fn refreshing_the_same_waiter_does_not_cause_an_idle_poll_loop() {
    let mut waiter: Option<Waker> = None;
    let (runnable, task, queue) = queued(poll_fn(move |cx| {
        // A readiness registry may notify a displaced waiter. No readiness is
        // delivered during this experiment: refreshing must not displace it.
        if !waiter.as_ref().is_some_and(|old| old.will_wake(cx.waker())) {
            if let Some(displaced) = waiter.replace(cx.waker().clone()) {
                displaced.wake();
            }
        }
        Poll::<()>::Pending
    }));
    let external = runnable.waker();
    assert!(!runnable.run());
    external.wake_by_ref();
    let ran_again = queue.try_recv().unwrap().run();
    let remained_idle = matches!(queue.try_recv(), Err(TryRecvError::Empty));
    assert!(
        !ran_again && remained_idle,
        "refresh queued a poll without a readiness event"
    );
    drop(task);
    assert!(!queue.try_recv().unwrap().run());
}

#[test]
fn different_allocations_of_the_same_future_type_have_distinct_wakers() {
    let (first, first_task, first_queue) = queued(pending::<()>());
    let (second, second_task, second_queue) = queued(pending::<()>());
    let first_waker = first.waker();
    let second_waker = second.waker();
    assert!(!first_waker.will_wake(&second_waker));
    assert!(!second_waker.will_wake(&first_waker));
    assert!(!first.run());
    assert!(!second.run());
    first_waker.wake();
    assert!(matches!(second_queue.try_recv(), Err(TryRecvError::Empty)));
    assert!(!first_queue.try_recv().unwrap().run());
    drop(first_task);
    drop(second_task);
    assert!(!first_queue.try_recv().unwrap().run());
    assert!(!second_queue.try_recv().unwrap().run());
}

#[test]
fn wakes_before_run_and_while_idle_are_coalesced() {
    let mut polls = 0;
    let (runnable, task, queue) = queued(poll_fn(move |_| {
        polls += 1;
        if polls == 1 {
            Poll::Pending
        } else {
            Poll::Ready(polls)
        }
    }));
    let waker = runnable.waker();
    waker.wake_by_ref();
    assert!(matches!(queue.try_recv(), Err(TryRecvError::Empty)));
    assert!(!runnable.run());
    waker.wake_by_ref();
    waker.clone().wake();
    let next = queue.try_recv().unwrap();
    assert!(matches!(queue.try_recv(), Err(TryRecvError::Empty)));
    assert!(!next.run());
    assert_eq!(poll_once(pin!(task)), Poll::Ready(2));
    waker.wake();
    assert!(matches!(queue.try_recv(), Err(TryRecvError::Disconnected)));
}

#[test]
fn wakes_inside_poll_are_deferred_and_coalesced() {
    let (tx, rx) = mpsc::channel();
    let mut first_poll = true;
    let future = poll_fn(move |cx| {
        if std::mem::take(&mut first_poll) {
            cx.waker().wake_by_ref();
            cx.waker().clone().wake();
            assert!(
                matches!(rx.try_recv(), Err(TryRecvError::Empty)),
                "scheduled during poll"
            );
            Poll::Pending
        } else {
            Poll::Ready(53)
        }
    });
    // Keep the receiver accessible after the first run, without waiting on a thread.
    let (queued_tx, queued_rx) = mpsc::channel();
    let (runnable, task) = spawn(future, move |r| {
        tx.send(()).unwrap();
        queued_tx.send(r).unwrap();
    });
    assert!(runnable.run());
    let next = queued_rx.try_recv().unwrap();
    assert!(matches!(queued_rx.try_recv(), Err(TryRecvError::Empty)));
    assert!(!next.run());
    assert_eq!(poll_once(pin!(task)), Poll::Ready(53));
}

#[test]
fn cancelling_a_parked_task_waits_for_cleanup_and_notifies_the_joiner() {
    let (drop_tx, drop_rx) = mpsc::channel();
    let guard = SignalOnDrop(drop_tx);
    let future = poll_fn(move |_| {
        let _held = &guard;
        Poll::<usize>::Pending
    });
    let (runnable, task, queue) = queued(future);
    let external = runnable.waker();
    assert!(!runnable.run());
    let (notify_tx, notify_rx) = mpsc::channel();
    let join_waker = Waker::from(std::sync::Arc::new(Notify(notify_tx)));
    let mut cx = Context::from_waker(&join_waker);
    let mut cancel = pin!(task.cancel());
    assert_eq!(cancel.as_mut().poll(&mut cx), Poll::Pending);
    assert!(matches!(drop_rx.try_recv(), Err(TryRecvError::Empty)));
    assert!(matches!(notify_rx.try_recv(), Err(TryRecvError::Empty)));
    external.wake_by_ref();
    let cleanup = queue.try_recv().unwrap();
    assert!(matches!(queue.try_recv(), Err(TryRecvError::Empty)));
    assert!(!cleanup.run());
    assert_eq!(drop_rx.try_recv(), Ok(()));
    assert_eq!(drop_rx.try_recv(), Err(TryRecvError::Disconnected));
    assert_eq!(notify_rx.try_recv(), Ok(()));
    assert_eq!(cancel.as_mut().poll(&mut cx), Poll::Ready(None));
    external.wake();
    assert!(matches!(queue.try_recv(), Err(TryRecvError::Disconnected)));
}

#[test]
fn dropping_an_unrun_runnable_resolves_a_fallible_join() {
    let (runnable, task, queue) = queued(poll_fn(|_| -> Poll<usize> {
        panic!("discarded runnable was polled");
    }));
    let waker = runnable.waker();
    {
        let mut task = pin!(task.fallible());
        assert_eq!(poll_once(task.as_mut()), Poll::Pending);
        drop(runnable);
        assert_eq!(poll_once(task.as_mut()), Poll::Ready(None));
    }
    waker.wake();
    assert!(matches!(queue.try_recv(), Err(TryRecvError::Disconnected)));
}

#[test]
fn completion_notifies_joiner_and_saved_waker_owns_task_until_dropped() {
    let (drop_tx, drop_rx) = mpsc::channel();
    let (tx, queue) = mpsc::channel();
    let (saved_tx, saved_rx) = mpsc::channel();
    let (runnable, task) = Builder::new().metadata(SignalOnDrop(drop_tx)).spawn(
        move |_| {
            poll_fn(move |cx| {
                saved_tx.send(cx.waker().clone()).unwrap();
                Poll::Ready(67)
            })
        },
        move |r| tx.send(r).unwrap(),
    );
    let (notify_tx, notify_rx) = mpsc::channel();
    let join_waker = Waker::from(std::sync::Arc::new(Notify(notify_tx)));
    let mut cx = Context::from_waker(&join_waker);
    {
        let mut task = pin!(task);
        assert_eq!(task.as_mut().poll(&mut cx), Poll::Pending);
        assert!(!runnable.run());
        assert_eq!(notify_rx.try_recv(), Ok(()));
        assert_eq!(task.as_mut().poll(&mut cx), Poll::Ready(67));
    }
    let saved = saved_rx.try_recv().unwrap();
    assert_eq!(drop_rx.try_recv(), Err(TryRecvError::Empty));
    saved.wake_by_ref();
    assert!(matches!(queue.try_recv(), Err(TryRecvError::Empty)));
    drop(saved);
    assert_eq!(drop_rx.try_recv(), Ok(()));
    assert_eq!(drop_rx.try_recv(), Err(TryRecvError::Disconnected));
    assert!(matches!(queue.try_recv(), Err(TryRecvError::Disconnected)));
}
