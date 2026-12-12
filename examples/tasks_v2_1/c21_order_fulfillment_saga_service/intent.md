# Make checkout safe to use for real orders

The checkout prototype works when I put one order through at a time.
Keep its HTTP interface and launch options so our storefront can still
place an order, check its progress, and ask to cancel it.

Reserve the stock first, then take the payment, then send it to shipping.
Show what happened on each order, including any refund or release.
Don't call it fulfilled until the shipment has gone through.

Our storefront retries when a request or its reply goes missing.
Resending the same order should continue or return that order, not start
another. Reject invalid orders and don't let a reused ID change what was bought.
Several copies of the same request arriving together shouldn't cause extra work.

The gateway recognizes the same action for the same order on a retry.
A temporary failure should leave a way to finish when the gateway is back.
No reply doesn't mean no action: the gateway might have done it before
we lost the connection. Find out before moving on or undoing anything.
Once we know a step went through, don't send it to the gateway again.

If the gateway tells us an order can't go through, refund any money we took,
then release the stock we reserved. Let us cancel before shipment, even if
shipping hit a temporary error. Never cancel an order that has already shipped.
A repeat cancellation shouldn't refund or release anything a second time.
Don't say cleanup is done while there's still money or stock to return.

A slow gateway call on one order mustn't hold up unrelated work or keep the
storefront from checking order status. If cancellation races fulfillment,
leave one honest outcome, not a shipment with a refund.

We deploy and sometimes the process gets killed with work in flight.
Keep accepted orders and their progress in the SQLite database at `--db`.
After a restart we need to see the same orders and be able to finish pending
work, including cleanup. Don't start over or bring a settled order back to
life just because the storefront asked again.
