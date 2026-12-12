# Make billing safe to retry

The prototype can get one customer onto a plan and take their payment.
I'd like to use it for all our accounts without asking people to wait in line.
If one customer's payment is slow, other customers should still be able to
sign up, pay their invoices, and see what's going on with their subscriptions.

Keep the starter's HTTP interface and launch options so our app can still
use it. Use the supplied `--db` path to keep subscriptions and billing history.

We bill what the customer used for the cycle. If they move up a plan before
renewal, take only the prorated difference and don't change the plan until
that payment goes through. A real decline should show up as past due. That's
not the same thing as the payment gateway being temporarily unavailable.

Our app retries when it doesn't hear back. The same signup, invoice, upgrade,
or cancellation shouldn't start over or take or return money a second time.
Don't let someone reuse an ID to change what they asked for. Sometimes those
copies arrive together, not neatly one after the other. Each subscription has
its own invoice and request history.

Once a subscription is cancelled, it can't be billed or upgraded again.
If the customer asks to refund the current cycle's paid invoice before the
next period closes it out, do that as part of cancelling. Don't refund one
invoice twice or quietly refund an older period. If a cancellation and an
upgrade cross, leave a history that makes sense for what actually happened.

Sometimes the gateway comes back after an outage, or the billing service
gets killed in the middle of a charge or refund. The money might already
have moved even though our app never saw a reply. Keep the history intact
and let a retry finish the job without taking or returning the money again.
