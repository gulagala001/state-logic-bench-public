# Recoverable payment settlement

This prototype connects our order ledger to the acquirer. A checkout receipt
means we accepted the job, not that the customer's money has moved yet.
Run several settlement workers against the same ledger without coordinating them by hand.
Keep the existing `node cli.ts` commands and the gateway adapter's wire interface.

`submit ORDER ACCOUNT CENTS` queues a charge; `get ORDER` reads the local receipt.
Use the merchant's order reference across replays. An exact resubmit returns the
current receipt; changing the account or amount under that reference is an error.
`cancel ORDER` is for queued work; once dispatch starts it must not erase a possible charge.
`refund ORDER` queues a full reversal of a confirmed charge, once even on replay.
Keep receipts and acquirer transaction IDs available after restarts.

`run` stays up and settles work from `LEDGER_DIR` using `PAYMENT_GATEWAY_URL`.
Use the gateway's transaction lookup before sending money in either direction.
A missing transaction isn't proof that an earlier request won't land later.
A broken connection isn't a decline. Resolve uncertain outcomes with the acquirer;
come back for unfinished work after a restart or a temporary gateway outage.

A frozen worker may wake up after another has finished the job. It must not
charge again or undo newer facts, including a reversal recorded in the meantime.
One account stuck at the gateway shouldn't stop other accounts from settling.
The starter's command output shows the receipts and the accepted command syntax.
