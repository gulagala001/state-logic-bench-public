# Make our webhook relay safe to leave running

We use this relay to send our customers' events to their webhook receivers.
The prototype gets an event through when I'm the only one using it.
Keep the HTTP interface and launch options so the apps sending events don't
have to change. Use the supplied `--db` path for the relay's state.

I want to be able to check what happened to an event without waiting for
its receiver. One customer's slow or broken webhook shouldn't hold up
another customer's submissions, deliveries, or status checks.

When a customer asks us to pause, stop sending their webhooks. Keep taking
and saving their events so they can go out when we resume. Other customers
shouldn't notice the pause at all.

Clients retry if they miss our reply. Sending the same event ID again
shouldn't send another webhook, even if several copies arrive together.
Don't let someone reuse an event ID to quietly change what they sent.
Customers should be able to use the same IDs as each other.

A receiver that's briefly down should catch up without anyone having to
resubmit events. If an event keeps failing, put it aside in dead-letter
so we can see what went wrong and replay it when the receiver is fixed.
Don't let replay send an event that's already been delivered.

Sometimes the relay is killed before it hears back. The receiver may have
already taken the event, so a missing reply isn't proof it didn't go out.
After a restart, keep our pauses and everything queued, delivered, or
set aside. Pick up unfinished work without delivering it twice or letting
retries build up without limit.
