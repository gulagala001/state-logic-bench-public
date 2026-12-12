# A readiness waiter can wake its own task repeatedly while idle

After switching from polling through a group of child futures to polling our
transport future directly, we started seeing repeated polls even when the
transport had no new readiness events. The readiness registration keeps an
owned copy of the waiter. On a later poll, the incoming waker can compare as
waking a different task even though it's still the same task. The registration
then replaces the old waiter and wakes it, which can put the task back on the
executor queue again.

Wakers obtained for the same live task should be recognized as such, whether
used in the current poll, saved from an earlier poll, or obtained by the
executor before polling. Different tasks must still be distinguishable.
Please fix the idle-poll issue without changing the public API or regressing
ordinary wakeups, cancellation, or awaiting the result.
