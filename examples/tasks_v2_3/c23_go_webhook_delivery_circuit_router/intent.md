# Keep webhook delivery moving when one destination breaks

We run a webhook router for customers whose destinations behave very differently.
A hanging receiver or a burst of failures must not hold up healthy destinations,
including another customer using the same receiver service.
Keep the starter's CLI, HTTP API, and receiver contract; run without external dependencies.

Once the router acknowledges an event, it owns it until delivery or a terminal decision.
A retry of the same enqueue returns the current event. Don't silently replace its
payload, or confuse an event with the same ID at another destination.

Back off from repeatedly failing destinations. When one comes back, test the water
before releasing its backlog. Paused and disabled destinations don't start new sends;
enabling one again should let its pending work continue, not revive canceled or dead work.

Delivery workers run as separate processes and can disappear without warning.
Another worker must be able to carry on, even if the original merely froze and later wakes.
A late request or response must not resurrect work or undo a newer decision.

A receiver can accept a webhook and then hang up before answering. Find out what
it recorded rather than sending the same effect again or declaring success on a guess.
This guarantee is for receivers that honor the starter's contract, not arbitrary URLs.

Keep delivery state and the pending backlog meaningful after a hard restart.
