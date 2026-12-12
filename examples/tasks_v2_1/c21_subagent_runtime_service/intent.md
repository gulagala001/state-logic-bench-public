# Keep the main assistant in the conversation

Our assistant hands off research to subagents so it can keep talking to the user.
The prototype in `server.py` works when I do one thing at a time. I need it to
work with multiple conversations open, even when a user changes their mind.

I want to hand off a task and check on it later, without waiting for its answer.
A slow worker shouldn't keep another session from getting its work done. If a
worker goes quiet or breaks, tell the assistant what happened and keep going.
One conversation must never be able to see or change another's work.

Sometimes a worker needs to ask the user a question. Show me its actual question
and let me send the answer back to that worker. If the user drops a topic, I
need to be able to stop just that task. Don't surface a late answer as a success
after cancellation, and don't take back work that's already finished.

Clients retry when a connection drops or the worker hits a temporary error.
Retrying a handoff isn't asking to do the work twice, and a reused task ID
shouldn't quietly replace a different request, yet a temporary worker failure
should still be able to recover and finish once the worker is healthy again.
The assistant may also be offline when something happens. It should be able to
come back, read its outstanding reports and acknowledge the ones it has handled.
Reading or acknowledging reports shouldn't change what happened to the task.

We restart this service during deploys and sometimes it just dies. Keep the
work we've accepted, the questions waiting on the user, and the reports and
acknowledgements we've recorded. Recover work that was in flight without doing
finished work again or leaving it stuck forever. This should stay usable over
time, not turn into an ever-growing pile of old report deliveries.

Keep the starter's HTTP interface and command-line options so the assistant
and worker can still talk to it. Use the supplied `--db` path to keep state.
