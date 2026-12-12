# Keep a seat safe while its payment catches up

Our appointment desk puts a short hold on a seat while a customer checks out.
A slot has room for one customer. If an unpaid hold expires or is cancelled,
let the next customer take it without waiting for the desk to reopen.

Customers sometimes go offline after pressing Confirm. Retrying the same
request must not take their money twice. Once money is taken, the seat is theirs,
even if the payment reply never arrived. Don't give away a seat while its payment
is unresolved. Recover with the same data directory after an outage or restart; a
committed payment should show up in status without the customer pressing Confirm again.

Use Node 24 and its built-in SQLite for the ledger. Run
`node src/server.ts --port PORT --data-dir DIR --acquirer-url URL`.

- `GET /health` reports readiness.
- `POST /holds` takes `{slotId, customerId, ttlMs}`; success returns `{holdId, expiresAt}` (Unix milliseconds).
- `POST /holds/:holdId/confirm` takes `{idempotencyKey, amountCents}`. Retry with the same key and amount.
- `GET /holds/:holdId` shows the hold's status; a completed confirm (including replay) and lookup return
  `{holdId, status: "confirmed", chargeId}`. A payment that's still being resolved needn't return a final receipt.
- `POST /holds/:holdId/cancel` releases an unpaid hold; don't undo a confirmed booking.

The acquirer takes `POST /charges` with `{paymentId, holdId, amountCents}`. It returns `{chargeId}`;
repeating the same payment ID and terms won't charge again. `GET /charges/:paymentId` looks up that
receipt (404 if absent). A failed or missing reply does not prove the charge was never made.
