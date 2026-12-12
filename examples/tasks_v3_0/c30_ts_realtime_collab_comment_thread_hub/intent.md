# Keep document review moving

Reviewers leave anchored threads, reply, and resolve or reopen them from several devices.
Finish the prototype so a stale screen cannot silently overwrite someone else's review.
A reconnecting client can submit replies and edits out of order. Hold future-revision work
until its predecessors land; stale work must not overwrite newer state. Retrying an `op_id`
within its document is not a new change, and the ID cannot be reused for different work.

Run `node src/cli.ts --port PORT --data-dir DIR --notifier-url URL` on Node 24 (`GET /health` for readiness).
Keep durable review state in SQLite under `DIR`. The HTTP paths below are under `/docs/:doc`:
- `POST /threads` takes `{thread_id, anchor, body}`; the anchor is a stable string supplied by the editor.
- `GET /threads/:thread` returns `{thread_id, anchor, body, revision, resolved, replies}`; replies contain `{reply_id, body}`.
- `POST /threads/:thread/replies` takes `{reply_id, body}`. Each accepted change advances the thread revision by one.
- `PATCH /threads/:thread` changes `body` or `resolved`, but only at the supplied `expected_rev`.
- `POST /batch` takes `{ops}`: each entry has `op_id`, `thread_id`, `expected_rev`, `kind` (`edit` or `reply`), and `body`; replies also have `reply_id`.
- `GET /events` is a document SSE stream of changed thread snapshots (the same JSON shape as GET).

A recipient named with `@handle` (letters, digits, underscores) gets notified once per comment, even across edits.
The notifier accepts `POST /mentions` at `URL` with `{key, doc_id, thread_id, recipient, reply_id?}` (omit `reply_id` for the opener).
It commits once per stable `key`; `GET /mentions/:key` can check for a receipt. A reply can disappear after commit.
Review changes do not wait for mention receipts. A stuck subscriber or notifier must not hold up other documents. After a pause or a kill and restart,
keep all accepted review changes and finish sending mentions without losing or duplicating any.
