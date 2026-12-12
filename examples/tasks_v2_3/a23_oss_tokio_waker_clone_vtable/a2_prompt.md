# Fix repeated waker registration in Tokio

In optimized builds, a custom future running under a current-thread runtime’s
`block_on` can save a clone of `Context::waker()` and then get `false` from
`Waker::will_wake` when comparing it with the context waker on the next poll,
even though both wake the same waiter. The same false change can occur on the
polling path that waits for task completion through `JoinSet`.

Code that relies on this comparison can repeatedly re-register an unchanged
waiter. If replacing a registration wakes the old waiter, an otherwise idle
future can end up polling itself repeatedly.

Fix this in the supplied workspace. A saved clone should be recognized as
waking the same waiter, without disrupting normal wakeups, task cancellation,
or collection of completed tasks. Submit a source patch.
